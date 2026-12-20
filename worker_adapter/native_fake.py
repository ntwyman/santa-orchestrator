"""Fixed test fixture. No provider, shell or environment-dependent task."""
import json
import sys
import time


def main(scenario):
    if scenario == "hang":
        time.sleep(120)
    if scenario in ("quota", "failure"):
        print("usage limit reached" if scenario == "quota" else "fixture failure", file=sys.stderr)
        return 1
    if scenario == "malformed":
        print("private fixture output")
        return 0
    if scenario == "overflow":
        print("x" * 300000)
        return 0
    print(json.dumps({"type": "turn.started"}))
    if scenario == "tool":
        print(json.dumps({"type": "item.started", "item": {"type": "command_execution"}}))
    print(json.dumps({"type": "item.completed", "item": {
        "type": "agent_message", "text": '{"answer":42}'}}))
    print(json.dumps({"type": "turn.completed", "usage": {
        "input_tokens": 20, "cached_input_tokens": 5, "output_tokens": 4}}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
