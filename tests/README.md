# Offline tests

Run the full Windows x64 fixture suite from the source root with the installed, locked CPython 3.12 environment. Install the pinned layout assets locally before testing. The suite creates synthetic PDFs and temporary task receipts. Subscription interactions use test doubles and loopback fixtures.

```powershell
$py = ".\PaperBridge-Lite\.venv\Scripts\python.exe"
$env:PYTHONPATH = "$PWD;$PWD\PaperBridge-Lite;$PWD\tests"
& $py -B -X utf8 -m unittest discover -s tests -p "test_*.py" -v
```

For a separate test environment, point `PAPERBRIDGE_TEST_ASSETS` at its installed BabelDOC asset directory. The file-system test for an 8.3 alias reports a skip when the test volume does not generate short names.
