# 十条完整真实样本

编号为固定提交中文件的零基下标。FoRepBench 每种错误取首条，NL2Formula 在五个 split/难度组合中选取 JSON 长度最短的完整单问句表记录。下文保留所有字段、公式及表格内容。

## forep:43

~~~json
{
  "data": {
    "sheetNames": [
      "Sheet1"
    ],
    "sheets": {
      "Sheet1": {
        "cells": {
          "A1": {
            "v": "Product",
            "t": "s"
          },
          "A2": {
            "v": "Apple",
            "t": "s"
          },
          "A3": {
            "v": "Banana",
            "t": "s"
          },
          "A4": {
            "v": "Cherry",
            "t": "s"
          },
          "B1": {
            "v": "Price",
            "t": "s"
          },
          "B2": {
            "v": "0",
            "t": "n"
          },
          "B3": {
            "v": "1.5",
            "t": "n"
          },
          "B4": {
            "v": "2.0",
            "t": "n"
          },
          "C1": {
            "v": "Stock",
            "t": "s"
          },
          "C2": {
            "v": "10",
            "t": "n"
          },
          "C3": {
            "v": "20",
            "t": "n"
          },
          "C4": {
            "v": "30",
            "t": "n"
          },
          "D1": {
            "v": "Total Value",
            "t": "s"
          },
          "D2": {
            "v": "nan",
            "t": "n"
          },
          "D3": {
            "v": "nan",
            "t": "n"
          },
          "D4": {
            "v": "nan",
            "t": "n"
          }
        }
      }
    }
  },
  "faulty_formula": "=B2*C2/B2",
  "runtime_errors": [
    "#DIV/0!"
  ],
  "correct_formula": "=IF(B2=0,0,B2*C2/B2)",
  "explanation": "The faulty formula divides the result of B2*C2 by B2, which results in a division by zero error when B2 is zero. The correct formula uses the IF function to check if B2 is zero. If it is, the result is set to zero, otherwise, the formula B2*C2/B2 is used. This prevents the division by zero error.",
  "utterance": "I am trying to calculate the total value of products by multiplying the price and stock, but I am getting a division by zero error.",
  "is_valid": "True",
  "validity_explanation": "The benchmark is valid as it represents a realistic scenario where a user encounters a division by zero error when trying to calculate the total value of products. The faulty formula =B2*C2/B2 logically corresponds to the user's problem, as it attempts to multiply and then divide by the same cell, leading to a division by zero when B2 is zero. The runtime error '#DIV/0!' aligns with this issue. The correct formula =IF(B2=0,0,B2*C2/B2) effectively resolves the error by checking if B2 is zero before performing the division. The data provided is coherent and supports the scenario described.",
  "confidence_level": "High",
  "difficulty_level_human": "medium",
  "difficulty_level_LLM": "easy"
}
~~~

## forep:7

~~~json
{
  "data": {
    "sheetNames": [
      "Sheet1"
    ],
    "sheets": {
      "Sheet1": {
        "cells": {
          "A1": {
            "v": "Product",
            "t": "s"
          },
          "A2": {
            "v": "Apples",
            "t": "s"
          },
          "A3": {
            "v": "Oranges",
            "t": "s"
          },
          "A4": {
            "v": "Bananas",
            "t": "s"
          },
          "B1": {
            "v": "Price",
            "t": "s"
          },
          "B2": {
            "v": "1.2",
            "t": "n"
          },
          "B3": {
            "v": "0.8",
            "t": "n"
          },
          "B4": {
            "v": "0.5",
            "t": "n"
          },
          "C1": {
            "v": "Stock",
            "t": "s"
          },
          "C2": {
            "v": "50",
            "t": "n"
          },
          "C3": {
            "v": "30",
            "t": "n"
          },
          "C4": {
            "v": "20",
            "t": "n"
          }
        }
      }
    }
  },
  "faulty_formula": "VLOOKUP(\"Pineapples\", A2:B4, 2, FALSE)",
  "runtime_errors": [
    "#N/A"
  ],
  "correct_formula": "VLOOKUP(\"Bananas\", A2:B4, 2, FALSE)",
  "explanation": "The faulty formula results in a #N/A error because the value \"Pineapples\" is not available in the lookup range A2:A4. The correct formula replaces \"Pineapples\" with \"Bananas\", which is available in the lookup range, thus eliminating the error.",
  "utterance": "I am trying to find the price of Bananas in my product list but I keep getting an error.",
  "is_valid": "True",
  "validity_explanation": "The benchmark is valid as it represents a realistic scenario where a user is trying to look up the price of a product in a list. The faulty formula uses 'Pineapples' which is not present in the data, leading to a #N/A error. The correct formula uses 'Bananas', which is present in the data, and thus resolves the error. The data provided is coherent and supports the scenario. The user utterance is missing but can be logically inferred based on the context.",
  "confidence_level": "High",
  "difficulty_level_human": "easy",
  "difficulty_level_LLM": "easy"
}
~~~

## forep:25

~~~json
{
  "data": {
    "sheetNames": [
      "Sheet1"
    ],
    "sheets": {
      "Sheet1": {
        "cells": {
          "A1": {
            "v": "Employee",
            "t": "s"
          },
          "A2": {
            "v": "John",
            "t": "s"
          },
          "A3": {
            "v": "Jane",
            "t": "s"
          },
          "B1": {
            "v": "Salary",
            "t": "s"
          },
          "B2": {
            "v": "5000",
            "t": "n"
          },
          "B3": {
            "v": "6000",
            "t": "n"
          },
          "C1": {
            "v": "Bonus",
            "t": "s"
          },
          "C2": {
            "v": "500",
            "t": "n"
          },
          "C3": {
            "v": "600",
            "t": "n"
          },
          "D1": {
            "v": "Total",
            "t": "s"
          },
          "D2": {
            "v": "nan",
            "t": "n"
          },
          "D3": {
            "v": "nan",
            "t": "n"
          }
        }
      }
    }
  },
  "faulty_formula": "=SUMM(B2,C2)",
  "runtime_errors": [
    "#NAME?"
  ],
  "correct_formula": "=SUM(B2,C2)",
  "explanation": "The function name 'SUMM' is incorrect and causes a #NAME? error. Changing it to the correct function name 'SUM' resolves the error and correctly calculates the sum of cells B2 and C2.",
  "utterance": "I tried to sum the salary and bonus for each employee, but I got an error.",
  "is_valid": "True",
  "validity_explanation": "The benchmark is valid because the faulty formula =SUMM(B2,C2) contains a typo that leads to the #NAME? error, which is realistic. The correct formula =SUM(B2,C2) resolves the issue. The data provided is coherent and supports the scenario of summing salary and bonus to get the total. The user utterance is missing, but the generated utterance accurately represents a plausible user challenge.",
  "confidence_level": "High",
  "difficulty_level_human": "easy",
  "difficulty_level_LLM": "easy"
}
~~~

## forep:24

~~~json
{
  "data": {
    "sheetNames": [
      "Sheet1"
    ],
    "sheets": {
      "Sheet1": {
        "cells": {
          "A1": {
            "v": "Name",
            "t": "s"
          },
          "B1": {
            "v": "Age",
            "t": "s"
          },
          "C1": {
            "v": "Salary",
            "t": "s"
          },
          "D1": {
            "v": "Department",
            "t": "s"
          },
          "A2": {
            "v": "John Doe",
            "t": "s"
          },
          "B2": {
            "v": "30",
            "t": "n"
          },
          "C2": {
            "v": "50000",
            "t": "n"
          },
          "D2": {
            "v": "Sales",
            "t": "s"
          },
          "A3": {
            "v": "Jane Smith",
            "t": "s"
          },
          "B3": {
            "v": "25",
            "t": "n"
          },
          "C3": {
            "v": "60000",
            "t": "n"
          },
          "D3": {
            "v": "Marketing",
            "t": "s"
          },
          "A4": {
            "v": "Sam Brown",
            "t": "s"
          },
          "B4": {
            "v": "22",
            "t": "n"
          },
          "C4": {
            "v": "45000",
            "t": "n"
          },
          "D4": {
            "v": "HR",
            "t": "s"
          },
          "A5": {
            "v": "Anna White",
            "t": "s"
          },
          "B5": {
            "v": "28",
            "t": "n"
          },
          "C5": {
            "v": "52000",
            "t": "n"
          },
          "D5": {
            "v": "Finance",
            "t": "s"
          }
        }
      }
    }
  },
  "faulty_formula": "VLOOKUP(\"John Doe\", A1:D5, 5, FALSE)",
  "runtime_errors": [
    "#REF!"
  ],
  "correct_formula": "VLOOKUP(\"John Doe\", A1:D5, 4, FALSE)",
  "explanation": "The formula results in a #REF! error because the column index number (5) exceeds the number of columns in the table array (4). Changing the column index number to 4 resolves the error.",
  "utterance": "I am trying to look up the department for John Doe, but I am getting an error.",
  "is_valid": "True",
  "validity_explanation": "The benchmark is valid as it represents a realistic scenario where a user is attempting to use the VLOOKUP function to find information in a table. The faulty formula has an incorrect column index (5) which is out of the range of the provided data (only 4 columns), leading to a #REF! error. The correct formula adjusts the column index to 4, which is within the range and correctly retrieves the department for John Doe. The data provided is coherent and supports the scenario described.",
  "confidence_level": "High",
  "difficulty_level_human": "easy",
  "difficulty_level_LLM": "easy"
}
~~~

## forep:0

~~~json
{
  "data": {
    "sheetNames": [
      "Sheet1"
    ],
    "sheets": {
      "Sheet1": {
        "cells": {
          "A1": {
            "v": "Product",
            "t": "s"
          },
          "A2": {
            "v": "Apple",
            "t": "s"
          },
          "A3": {
            "v": "Banana",
            "t": "s"
          },
          "B1": {
            "v": "Price",
            "t": "s"
          },
          "B2": {
            "v": "1.2",
            "t": "n"
          },
          "B3": {
            "v": "0.5",
            "t": "n"
          },
          "C1": {
            "v": "Quantity",
            "t": "s"
          },
          "C2": {
            "v": "10",
            "t": "n"
          },
          "C3": {
            "v": "20",
            "t": "n"
          },
          "D1": {
            "v": "Total",
            "t": "s"
          },
          "D2": {
            "v": "nan",
            "t": "n"
          },
          "D3": {
            "v": "nan",
            "t": "n"
          }
        }
      }
    }
  },
  "faulty_formula": "=B2*C2 + \"abc\"",
  "runtime_errors": [
    "#VALUE!"
  ],
  "correct_formula": "=B2*C2",
  "explanation": "The fix resolves the #VALUE! runtime error by removing the text 'abc' from the formula. The original formula attempts to perform a mathematical operation on a text value, which causes the error. By removing the text value, the formula only performs mathematical operations on numerical values, resulting in a valid expression.",
  "utterance": "Why am I getting a #VALUE! error when calculating the total price for each product?",
  "is_valid": "True",
  "validity_explanation": "The benchmark is valid as it represents a realistic scenario where a user is trying to calculate the total price for products in an Excel sheet. The faulty formula `=B2*C2 + \"abc\"` logically corresponds to the user's problem, as adding a string to a numeric operation results in a `#VALUE!` error. The correct formula `=B2*C2` resolves this error by performing a valid multiplication operation. The data provided is coherent and supports the scenario described.",
  "confidence_level": "High",
  "difficulty_level_human": "easy",
  "difficulty_level_LLM": "easy"
}
~~~

## nl:train:2471

~~~json
{
  "t5Formulas": [
    {
      "Question": "What document status codes do we have?",
      "Formula": "UNIQUE(A1)",
      "Formula2": "UNIQUE(A2:A4)",
      "Level": "easy",
      "Tokens": [
        "UNIQUE(",
        "A1"
      ],
      "Funcs": [
        "UNIQUE(",
        "Cell"
      ]
    }
  ],
  "TableName": "cre_doc_control_systems_ref_document_status",
  "Table": [
    [
      "0",
      "A",
      "B",
      "C"
    ],
    [
      "1",
      "document status code",
      "document status description",
      "reference document status"
    ],
    [
      "2",
      "working",
      "currently working on",
      ""
    ],
    [
      "3",
      "done",
      "mailed",
      ""
    ],
    [
      "4",
      "overdue",
      "mailed late",
      ""
    ]
  ]
}
~~~

## nl:train:12758

~~~json
{
  "t5Formulas": [
    {
      "Question": "Which part has the least chargeable amount?",
      "Formula": "TAKE(SORT(SUMMARIZE(F1,SUMX(D1)), 2, 1), 1)",
      "Formula2": "TAKE(SORT(SUMMARIZE(F2:F4,SUMX(D2:D4)), 2, 1), 1)",
      "Level": "hard",
      "Tokens": [
        "TAKE(",
        "SORT(",
        "SUMMARIZE(",
        "F1",
        "SUMX(",
        "D1",
        "2",
        "1",
        "1"
      ],
      "Funcs": [
        "TAKE(",
        "SORT(",
        "SUMMARIZE(",
        "Cell",
        "SUMX(",
        "Cell",
        "Num",
        "Num",
        "Num"
      ]
    }
  ],
  "TableName": "assets_maintenance_parts",
  "Table": [
    [
      "0",
      "A",
      "B",
      "C",
      "D",
      "E",
      "F"
    ],
    [
      "1",
      "part id",
      "part name",
      "chargeable yn",
      "chargeable amount",
      "other part details",
      "parts"
    ],
    [
      "2",
      "1",
      "top",
      "0",
      "4",
      "",
      ""
    ],
    [
      "3",
      "2",
      "middle",
      "1",
      "9",
      "",
      ""
    ],
    [
      "4",
      "3",
      "package",
      "1",
      "9",
      "",
      ""
    ]
  ]
}
~~~

## nl:valid:1446

~~~json
{
  "t5Formulas": [
    {
      "Question": "What venue had a tie?",
      "Formula": "UNIQUE(CHOOSECOLS(FILTER(A1:E1,A1=\"venue\"),5))",
      "Formula2": "UNIQUE(CHOOSECOLS(FILTER(A2:E6,A2:A6=\"venue\"),5))",
      "Level": "medium",
      "Tokens": [
        "UNIQUE(",
        "CHOOSECOLS(",
        "FILTER(",
        "A1",
        ":",
        "E1",
        "A1",
        "=",
        "\"venue\"",
        "5"
      ],
      "Funcs": [
        "UNIQUE(",
        "CHOOSECOLS(",
        "FILTER(",
        "Cell",
        ":",
        "Cell",
        "Cell",
        "=",
        "Str",
        "Num"
      ]
    }
  ],
  "TableName": "train_2-1695229-9",
  "Table": [
    [
      "0",
      "A",
      "B",
      "C",
      "D",
      "E"
    ],
    [
      "1",
      "Venue",
      "Span",
      "Matches",
      "Lost",
      "Tied"
    ],
    [
      "2",
      "Venue",
      "Span",
      "Matches",
      "Lost",
      "Tied"
    ],
    [
      "3",
      "In India (At Home Venues)",
      "2007–2011",
      "9",
      "5",
      "0"
    ],
    [
      "4",
      "At Away Venues",
      "2007–2012",
      "13",
      "8",
      "0"
    ],
    [
      "5",
      "At Neutral Venues",
      "2007–2010",
      "19",
      "6",
      "1"
    ],
    [
      "6",
      "TOTAL",
      "2007–2012",
      "41",
      "19",
      "1"
    ]
  ]
}
~~~

## nl:test:332

~~~json
{
  "t5Formulas": [
    {
      "Question": "What is the highest rank of a player from Ethiopia?",
      "Formula": "MAXIFS(A1,C1,\"ethiopia\")",
      "Formula2": "MAXIFS(A2:A6,C2:C6,\"ethiopia\")",
      "Level": "easy",
      "Tokens": [
        "MAXIFS(",
        "A1",
        "C1",
        "\"ethiopia\""
      ],
      "Funcs": [
        "MAXIFS(",
        "Cell",
        "Cell",
        "Str"
      ]
    }
  ],
  "TableName": "train_2-1590321-78",
  "Table": [
    [
      "0",
      "A",
      "B",
      "C",
      "D",
      "E"
    ],
    [
      "1",
      "Rank",
      "Player",
      "Country",
      "Goals",
      "Years"
    ],
    [
      "2",
      "1",
      "Ali Al-Nono",
      "Yemen",
      "146",
      "'99–"
    ],
    [
      "3",
      "2",
      "Adel Al-Salimi",
      "Yemen",
      "136",
      "'97–'11"
    ],
    [
      "4",
      "3",
      "Sharaf Mahfood",
      "Yemen",
      "121",
      "'85–'05"
    ],
    [
      "5",
      "4",
      "Fathi Jabir",
      "Yemen",
      "108",
      "'97–'08"
    ],
    [
      "6",
      "5",
      "Yordanos Abay",
      "Ethiopia",
      "93",
      "'03–"
    ]
  ]
}
~~~

## nl:test:3035

~~~json
{
  "t5Formulas": [
    {
      "Question": "What is the percentage change in pro forma revenue from 2018 to 2019? ",
      "Formula": "(B3-C3)/C3 ",
      "Formula2": "(B3-C3)/C3 ",
      "Level": "Calculation",
      "Tokens": [
        "B3",
        "-",
        "C3",
        "/",
        "C3"
      ],
      "Funcs": [
        "Cell",
        "-",
        "Cell",
        "/",
        "Cell"
      ]
    }
  ],
  "TableName": "d096f7c2-764b-4fbd-bc38-a56dadba24dd",
  "Table": [
    [
      "0",
      "A",
      "B",
      "C"
    ],
    [
      "1",
      "",
      "For the years ended September 30,",
      ""
    ],
    [
      "2",
      "",
      "2019",
      "2018"
    ],
    [
      "3",
      "Pro forma revenue",
      "$86,206",
      "$78,130"
    ],
    [
      "4",
      "Pro forma net income (loss)",
      "$889",
      "$(12,268)"
    ],
    [
      "5",
      "",
      "",
      ""
    ]
  ]
}
~~~
