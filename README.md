# File_Analyzer

## Установка
```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e ".[test]"
```

```bash
python -m streamstats analyze logs.jsonl --format [jsonl/csv] --output report.json [--skip-invalid]
```
## Проверка
```bash
python -m pytest
ruff check .
```
