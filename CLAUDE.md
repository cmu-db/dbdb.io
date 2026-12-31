# Development Guidelines

1. Never use inline CSS. Always put formatting style in "static/core/css/".
2. Prefer Bootstrap v5.3 constructs for padding, margins, spacing, displays, and sizes. Write custom CSS for these only where Bootstrap has no equivalent.
3. Every Django command should extend `DbdbBaseCommand` found in "dbdb/core/management/base.py".
4. Never run tests on the production database defined in ".env". Always use the test database defined in "dbdb/test_settings.py".
