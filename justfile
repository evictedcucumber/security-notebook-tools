set shell := ["bash", "-euo", "pipefail", "-c"]
set positional-arguments

# List recipes
default:
    @just --list

# Install the locked dependencies
sync:
    uv sync --locked

# Run the tests; extra arguments go to pytest
test *args:
    uv run pytest "$@"

# Check lint and formatting
lint:
    uv run ruff check .
    uv run ruff format --check .

# Fix lint and format the code
fmt:
    uv run ruff format .
    uv run ruff check --fix .

# Build the sdist and wheel
build:
    uv build

# Run lint and tests
check: lint test
