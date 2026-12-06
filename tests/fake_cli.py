import argparse
import json
import os
import sys


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", choices=("text", "jsonl", "jsonl-values"), default="text")
    parser.add_argument("--model")
    parser.add_argument("--cwd")
    parser.add_argument("--session")
    parser.add_argument("--readonly", action="store_true")
    parser.add_argument("--prompt")
    parser.add_argument("--show-args", action="store_true")
    parser.add_argument("--exit", type=int, default=0)
    parser.add_argument("--encoding", default="utf-8")
    parser.add_argument("--stderr")
    parser.add_argument("--env", action="append", default=[])
    args = parser.parse_args()

    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding=args.encoding, newline="\n", line_buffering=True)
    sys.stderr.reconfigure(encoding=args.encoding, newline="\n", line_buffering=True)
    if args.stderr:
        print(args.stderr, file=sys.stderr)
    stdin = sys.stdin.read()
    prompt = stdin if args.prompt is None else args.prompt
    if args.env:
        print(json.dumps({key: os.environ.get(key) for key in args.env}))
    elif args.show_args:
        print(json.dumps({"model": args.model, "cwd": args.cwd, "readonly": args.readonly,
                          "prompt": prompt, "stdin": stdin}, ensure_ascii=False))
    elif args.output == "jsonl":
        print("这行不是 JSON")
        print(json.dumps({"meta": {"session": args.session or "session-new"}}))
        for chunk in (prompt[:3], prompt[3:]):
            print(json.dumps({"message": {"content": chunk}}, ensure_ascii=False))
    elif args.output == "jsonl-values":
        for value in json.loads(prompt):
            print(json.dumps(value, ensure_ascii=False))
    else:
        sys.stdout.write(prompt)
        sys.stdout.flush()
    return args.exit


if __name__ == "__main__":
    sys.exit(main())
