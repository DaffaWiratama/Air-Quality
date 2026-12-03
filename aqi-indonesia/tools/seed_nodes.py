"""Register the planned 20 nodes and print their tokens once.

Run on the VPS after deploying:  python3 tools/seed_nodes.py
Tokens are printed to stdout only and stored hashed. Copy each one into the
node's firmware config; there is no way to recover it afterwards.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import local_nodes  # noqa: E402
import local_store  # noqa: E402


def main():
    local_store.init()
    tokens = local_nodes.seed_local_store()
    if not tokens:
        print("All nodes already registered. Use --force to reissue tokens.")
        return
    print(f"{'node_id':<12} {'token':<36} name")
    print("-" * 96)
    for node_id, name, *_ in local_nodes.NODES:
        if node_id in tokens:
            print(f"{node_id:<12} {tokens[node_id]:<36} {name}")
    print()
    print("Store these in the firmware. Only the hash is kept on the server.")


if __name__ == "__main__":
    main()
