# File_Analyzer

## Установка
```bash
python / py -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate / .venv\bin\activate.bat
pip install -e .
```

```bash
python -m streamstats analyze [INPUT PATH/NAME] --format [jsonl/csv] --output [OUTPUT PATH/NAME] [--skip-invalid]

python -m streamstats analyze examples/test.jsonl --format jsonl --output report.json
```
## Проверка
```bash
python -m pytest
ruff check .
```
