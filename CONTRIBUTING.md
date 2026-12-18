# Contributing

## Development

```bash
python -m pip install -e .
PYTHONPATH=src python -m unittest discover -s tests -v
```

The package must keep zero runtime dependencies. New code needs a test that
exercises both the happy path and the failure path it introduces.

## Pull requests

1. Describe the routing or protocol behaviour being changed.
2. Add or update tests.
3. Run the full test suite locally.
4. Keep changes focused; unrelated refactors belong in a separate PR.

## Reporting bugs

Include the Python version, the command you ran, and the provider error
message. Never paste API keys, cookies, or full prompts into an issue.

