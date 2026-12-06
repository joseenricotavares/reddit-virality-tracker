.PHONY: check lint types test

# The same commands as the workflow: a green `make check` and a green CI are the same claim.
check: lint types test

lint:
	ruff check .
	ruff format --check .

types:
	mypy src/reddit_virality_tracker

test:
	pytest --cov=reddit_virality_tracker --cov-report=term-missing --cov-fail-under=80
