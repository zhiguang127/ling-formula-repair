"""BF16 LoRA fine-tuning for Ling-3.0-tiny (bailing_hybrid) with completion-only loss masking.

Key architectural safeguards verified against Ling-3.0-tiny (BailingMoeV3Config):
  1. Exact chat template alignment (`enable_thinking=False`): prompt ends with
     `<role>ASSISTANT</role>\\n<think></think>`, and loss is computed ONLY on the
     assistant formula tokens + `<|role_end|>` EOS token (prompt tokens masked to -100).
  2. Never passes `token_type_ids` (rejected by Ling-3.0-tiny forward).
  3. Targets ALL hybrid attention projections (linear attention + MLA) and always-active
     dense/shared MLP projections via explicit module-name matching while excluding the
     8,832 sparse routed expert weights (`mlp.experts.*`) for stable, fast MoE LoRA.
  4. Evaluates periodically on zero-overlap NL2Formula valid set and saves the best
     checkpoint by `eval_loss` cleanly as a PEFT adapter ready for `scripts/run_inference.py`.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import math
from pathlib import Path
import re
from time import perf_counter

import torch
from torch.utils.data import Dataset
from transformers import (
    AutoModelForCausalLM,
    AutoTokenizer,
    Trainer,
    TrainingArguments,
    set_seed,
)
from peft import LoraConfig, TaskType, get_peft_model

from src.dataset_loader import SFT_DATA, save_json

# Regex matching all attention projections (linear attn + MLA) + dense/shared MLP,
# strictly excluding the 128 sparse routed experts (`mlp.experts.*`).
LING_TARGET_REGEX = (
    r"^model\.layers\.\d+\.attention\."
    r"(q_proj|k_proj|v_proj|o_proj|q_a_proj|q_b_proj|kv_a_proj_with_mqa|kv_b_proj|dense|g_proj)$"
    r"|^model\.layers\.\d+\.mlp\.(?:shared_experts\.)?(gate_proj|up_proj|down_proj)$"
)


def render_prompt_and_completion(tokenizer, messages: list[dict[str, str]]) -> tuple[list[int], list[int]]:
    """Tokenize prompt and completion with exact chat-template verification."""
    assert len(messages) >= 2 and messages[-1]["role"] == "assistant"
    prompt_msgs = messages[:-1]
    prompt_text = tokenizer.apply_chat_template(
        prompt_msgs,
        tokenize=False,
        add_generation_prompt=True,
        enable_thinking=False,
    )
    full_text = tokenizer.apply_chat_template(
        messages,
        tokenize=False,
        add_generation_prompt=False,
        enable_thinking=False,
    )
    if not full_text.startswith(prompt_text):
        raise ValueError(
            f"Chat template prefix mismatch:\nPROMPT={prompt_text[-80:]!r}\nFULL={full_text[-120:]!r}"
        )
    completion_text = full_text[len(prompt_text) :]
    prompt_ids = tokenizer.encode(prompt_text, add_special_tokens=False)
    comp_ids = tokenizer.encode(completion_text, add_special_tokens=False)
    return prompt_ids, comp_ids


class FormulaRepairSFTDataset(Dataset):
    def __init__(self, path: Path, tokenizer, max_seq_len: int = 2048):
        self.samples: list[dict[str, list[int]]] = []
        skipped_long = 0
        max_seen = 0
        with path.open(encoding="utf-8") as f:
            for idx, line in enumerate(f):
                if not line.strip():
                    continue
                row = json.loads(line)
                prompt_ids, comp_ids = render_prompt_and_completion(tokenizer, row["messages"])
                input_ids = prompt_ids + comp_ids
                max_seen = max(max_seen, len(input_ids))
                if len(input_ids) > max_seq_len:
                    skipped_long += 1
                    continue
                labels = [-100] * len(prompt_ids) + comp_ids
                self.samples.append(
                    {
                        "input_ids": input_ids,
                        "attention_mask": [1] * len(input_ids),
                        "labels": labels,
                    }
                )
                if idx < 3:
                    # Sanity check exact token boundary on first samples.
                    decoded_comp = tokenizer.decode(comp_ids, skip_special_tokens=False)
                    assert row["messages"][-1]["content"] in decoded_comp, (
                        f"Completion mismatch: {decoded_comp!r}"
                    )
        self.max_seen = max_seen
        self.skipped_long = skipped_long

    def __len__(self) -> int:
        return len(self.samples)

    def __getitem__(self, idx: int) -> dict[str, list[int]]:
        return self.samples[idx]


@dataclass
class PadCollator:
    pad_token_id: int
    pad_to_multiple_of: int = 8

    def __call__(self, features: list[dict[str, list[int]]]) -> dict[str, torch.Tensor]:
        max_len = max(len(f["input_ids"]) for f in features)
        if self.pad_to_multiple_of > 1:
            max_len = int(math.ceil(max_len / self.pad_to_multiple_of) * self.pad_to_multiple_of)
        input_ids, attention_mask, labels = [], [], []
        for f in features:
            pad_n = max_len - len(f["input_ids"])
            input_ids.append(f["input_ids"] + [self.pad_token_id] * pad_n)
            attention_mask.append(f["attention_mask"] + [0] * pad_n)
            labels.append(f["labels"] + [-100] * pad_n)
        return {
            "input_ids": torch.tensor(input_ids, dtype=torch.long),
            "attention_mask": torch.tensor(attention_mask, dtype=torch.long),
            "labels": torch.tensor(labels, dtype=torch.long),
        }


def resolve_target_modules(model, target_mode: str) -> str | list[str]:
    if target_mode == "attn_and_shared_mlp":
        matched = [
            name
            for name, mod in model.named_modules()
            if isinstance(mod, torch.nn.Linear) and re.fullmatch(LING_TARGET_REGEX, name)
        ]
        if not matched:
            raise RuntimeError("LING_TARGET_REGEX matched 0 linear layers!")
        return LING_TARGET_REGEX
    if target_mode == "attn_only":
        return [
            "q_proj",
            "k_proj",
            "v_proj",
            "o_proj",
            "q_a_proj",
            "q_b_proj",
            "kv_a_proj_with_mqa",
            "kv_b_proj",
            "dense",
            "g_proj",
        ]
    raise ValueError(f"Unknown target_mode: {target_mode}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--model", default="inclusionAI/Ling-3.0-tiny")
    ap.add_argument("--local-only", action="store_true")
    ap.add_argument("--train-file", type=Path, default=SFT_DATA / "v3/sft_train_messages_v3.jsonl")
    ap.add_argument("--valid-file", type=Path, default=SFT_DATA / "v3/sft_valid_messages_v3.jsonl")
    ap.add_argument("--output-dir", type=Path, required=True)
    ap.add_argument("--target-mode", choices=["attn_and_shared_mlp", "attn_only"], default="attn_and_shared_mlp")
    ap.add_argument("--lora-r", type=int, default=16)
    ap.add_argument("--lora-alpha", type=int, default=32)
    ap.add_argument("--lora-dropout", type=float, default=0.05)
    ap.add_argument("--epochs", type=float, default=3.0)
    ap.add_argument("--lr", type=float, default=1.5e-4)
    ap.add_argument("--warmup-ratio", type=float, default=0.06)
    ap.add_argument("--weight-decay", type=float, default=0.01)
    ap.add_argument("--batch-size", type=int, default=2)
    ap.add_argument("--eval-batch-size", type=int, default=4)
    ap.add_argument("--grad-accum", type=int, default=8)
    ap.add_argument("--max-seq-len", type=int, default=2048)
    ap.add_argument("--eval-steps", type=int, default=40)
    ap.add_argument(
        "--save-total-limit",
        type=int,
        default=3,
        help="Max checkpoints kept (0 = keep all; needed for OOD execution-based selection via scripts/select_checkpoint.py).",
    )
    ap.add_argument("--logging-steps", type=int, default=10)
    ap.add_argument("--seed", type=int, default=20261127)
    ap.add_argument(
        "--attn-implementation",
        default="eager",
        help="Attention backend passed to from_pretrained (default 'eager' for Ling-3.0-tiny KDA/MLA stability).",
    )
    ap.add_argument("--no-grad-ckpt", action="store_true")
    args = ap.parse_args()

    set_seed(args.seed)
    t_start = perf_counter()
    args.output_dir.mkdir(parents=True, exist_ok=True)

    tokenizer = AutoTokenizer.from_pretrained(
        args.model, trust_remote_code=True, local_files_only=args.local_only
    )
    if tokenizer.pad_token_id is None:
        tokenizer.pad_token = tokenizer.eos_token
    tokenizer.padding_side = "right"

    train_ds = FormulaRepairSFTDataset(args.train_file, tokenizer, max_seq_len=args.max_seq_len)
    valid_ds = FormulaRepairSFTDataset(args.valid_file, tokenizer, max_seq_len=args.max_seq_len)
    print(
        f"Loaded train={len(train_ds)} (max_len={train_ds.max_seen}, skipped={train_ds.skipped_long}), "
        f"valid={len(valid_ds)} (max_len={valid_ds.max_seen}, skipped={valid_ds.skipped_long})"
    )

    model = AutoModelForCausalLM.from_pretrained(
        args.model,
        dtype=torch.bfloat16,
        attn_implementation=args.attn_implementation,
        trust_remote_code=True,
        local_files_only=args.local_only,
    )
    model.config.use_cache = False
    if not args.no_grad_ckpt:
        model.gradient_checkpointing_enable(gradient_checkpointing_kwargs={"use_reentrant": False})
        model.enable_input_require_grads()

    target_modules = resolve_target_modules(model, args.target_mode)
    lora_cfg = LoraConfig(
        task_type=TaskType.CAUSAL_LM,
        r=args.lora_r,
        lora_alpha=args.lora_alpha,
        lora_dropout=args.lora_dropout,
        bias="none",
        target_modules=target_modules,
    )
    model = get_peft_model(model, lora_cfg)
    model.print_trainable_parameters()

    # Count trainable params explicitly for logging.
    trainable_params = sum(p.numel() for p in model.parameters() if p.requires_grad)
    total_params = sum(p.numel() for p in model.parameters())

    train_args = TrainingArguments(
        output_dir=str(args.output_dir / "checkpoints"),
        num_train_epochs=args.epochs,
        per_device_train_batch_size=args.batch_size,
        per_device_eval_batch_size=args.eval_batch_size,
        gradient_accumulation_steps=args.grad_accum,
        learning_rate=args.lr,
        lr_scheduler_type="cosine",
        warmup_ratio=args.warmup_ratio,
        weight_decay=args.weight_decay,
        max_grad_norm=1.0,
        bf16=True,
        group_by_length=True,
        ddp_find_unused_parameters=False,
        logging_steps=args.logging_steps,
        eval_strategy="steps",
        eval_steps=args.eval_steps,
        save_strategy="steps",
        save_steps=args.eval_steps,
        save_total_limit=(args.save_total_limit or None),
        load_best_model_at_end=True,
        metric_for_best_model="eval_loss",
        greater_is_better=False,
        dataloader_num_workers=2,
        remove_unused_columns=False,
        report_to="none",
        seed=args.seed,
    )

    collator = PadCollator(pad_token_id=tokenizer.pad_token_id)
    trainer = Trainer(
        model=model,
        args=train_args,
        train_dataset=train_ds,
        eval_dataset=valid_ds,
        data_collator=collator,
    )

    # Record initial (step 0) eval loss before training starts.
    init_eval = trainer.evaluate()
    if trainer.is_world_process_zero():
        print(f"Initial valid eval_loss (step 0): {init_eval['eval_loss']:.4f}", flush=True)

    train_out = trainer.train()
    final_eval = trainer.evaluate()
    if trainer.is_world_process_zero():
        print(f"Best-checkpoint valid eval_loss: {final_eval['eval_loss']:.4f}", flush=True)
        best_adapter_dir = args.output_dir / "best_adapter"
        best_adapter_dir.mkdir(parents=True, exist_ok=True)
        unwrapped = trainer.accelerator.unwrap_model(trainer.model)
        unwrapped.save_pretrained(str(best_adapter_dir))
        tokenizer.save_pretrained(str(best_adapter_dir))

        elapsed_s = round(perf_counter() - t_start, 2)
        world_size = max(1, trainer.args.world_size)
        summary = dict(
            model=args.model,
            attn_implementation=args.attn_implementation,
            target_mode=args.target_mode,
            lora_r=args.lora_r,
            lora_alpha=args.lora_alpha,
            lora_dropout=args.lora_dropout,
            trainable_params=trainable_params,
            total_params=total_params,
            trainable_pct=round(100.0 * trainable_params / total_params, 4),
            train_samples=len(train_ds),
            valid_samples=len(valid_ds),
            epochs=args.epochs,
            lr=args.lr,
            world_size=world_size,
            effective_batch_size=args.batch_size * args.grad_accum * world_size,
            init_eval_loss=round(float(init_eval["eval_loss"]), 5),
            best_eval_loss=round(float(final_eval["eval_loss"]), 5),
            best_checkpoint=trainer.state.best_model_checkpoint,
            train_loss=round(float(train_out.training_loss), 5),
            global_step=trainer.state.global_step,
            elapsed_seconds=elapsed_s,
            log_history=trainer.state.log_history,
        )
        save_json(args.output_dir / "training_summary.json", summary)
        print(f"Saved best LoRA adapter to {best_adapter_dir} in {elapsed_s}s.", flush=True)


if __name__ == "__main__":
    main()
