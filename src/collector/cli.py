import argparse
import csv
import json
import sys

from .discovery import ranked_terms
from .sample import benchmark, example


def main():
    cli = argparse.ArgumentParser()
    sub = cli.add_subparsers(dest="action", required=True)
    sub.add_parser("demo")
    rank = sub.add_parser("rank")
    rank.add_argument("--group", required=True)
    rank.add_argument("--minimum", type=int, default=3)
    b = sub.add_parser("benchmark")
    b.add_argument("--jobs", type=int, default=1, choices=range(1, 21))
    b.add_argument("--shard", type=int, choices=range(20))
    args = cli.parse_args()
    if args.action == "rank":
        if args.minimum < 2:
            cli.error("minimum is 2")
        print(json.dumps(ranked_terms(csv.reader(sys.stdin), args.group, args.minimum)))
    elif args.action == "benchmark":
        print("SAMPLE " + json.dumps(benchmark(args.jobs, args.shard), separators=(",", ":")))
    else:
        print(json.dumps(example()))


if __name__ == "__main__":
    main()
