import argparse
import json

from .sample import benchmark, example


def main():
    cli = argparse.ArgumentParser()
    sub = cli.add_subparsers(dest="action", required=True)
    sub.add_parser("demo")
    b = sub.add_parser("benchmark")
    b.add_argument("--jobs", type=int, default=1, choices=range(1, 21))
    b.add_argument("--shard", type=int, choices=range(20))
    args = cli.parse_args()
    if args.action == "benchmark":
        print("SAMPLE " + json.dumps(benchmark(args.jobs, args.shard), separators=(",", ":")))
    else:
        print(json.dumps(example()))


if __name__ == "__main__":
    main()
