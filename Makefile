.PHONY: test demo run review bench review-demo

test:
	python3 -m unittest

demo:
	python3 -m service demo

run:
	python3 -m service serve

review-demo:
	python3 -m service --db state/review-demo.sqlite3 demo --scenario fixtures/review_scenario.json

review:
	python3 tools/review_report.py

bench:
	python3 tools/bench_recheck.py --stress
