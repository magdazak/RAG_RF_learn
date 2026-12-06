"""
Terminal chat client for the RAG API (no UI needed).

Uses the same `session_id` for every turn, so follow-up questions are
rewritten into standalone questions by the server.

PRECONDITIONS:
  - API server is running:  uvicorn api_server:app --port 8000  (or your usual start command)
  - Standard library only (no extra dependencies).

USAGE:
  python chat_cli.py
  python chat_cli.py --collection product_docs --project PRODUCT_A --type keyword
  python chat_cli.py --session my-chat --base-url http://localhost:8000

CHAT COMMANDS:
  /reset   clear the conversation (deletes the server-side session)
  /quit    exit (empty line also exits)
"""

import argparse
import json
import sys
import urllib.error
import urllib.request
import uuid


def ask(base_url: str, session_id: str, question: str, args: argparse.Namespace) -> dict:
    """Send one question to POST /api/v1/query/json and return the parsed response."""
    body = {"question": question, "collection_name": args.collection, "session_id": session_id}
    if args.project:
        body["project"] = args.project
    if args.type:
        body["type"] = args.type

    req = urllib.request.Request(
        f"{base_url}/api/v1/query/json",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=args.timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def reset(base_url: str, session_id: str, timeout: int) -> None:
    """Clear the server-side session via DELETE /api/v1/query/session/{session_id}."""
    req = urllib.request.Request(
        f"{base_url}/api/v1/query/session/{session_id}",
        method="DELETE",
    )
    with urllib.request.urlopen(req, timeout=timeout):
        pass


def main() -> int:
    parser = argparse.ArgumentParser(description="Terminal chat client for the RAG API")
    parser.add_argument("--base-url", default="http://localhost:8000", help="API base URL")
    parser.add_argument("--collection", default="product_docs", help="ChromaDB collection name")
    parser.add_argument("--project", default=None, help="Optional project filter")
    parser.add_argument("--type", default=None, help="Optional type filter (e.g. keyword)")
    parser.add_argument("--session", default=None, help="Session id (default: random)")
    parser.add_argument("--timeout", type=int, default=180, help="Request timeout in seconds")
    args = parser.parse_args()

    base_url = args.base_url.rstrip("/")
    session_id = args.session or f"chat-{uuid.uuid4().hex[:8]}"

    print(f"Chat with {base_url} (session: {session_id})")
    print("Commands: /reset, /quit (empty line also quits)\n")

    while True:
        try:
            question = input("You> ").strip()
        except (KeyboardInterrupt, EOFError):
            print()
            break

        if not question or question in ("/quit", "/exit"):
            break

        if question == "/reset":
            try:
                reset(base_url, session_id, args.timeout)
                print("Conversation reset.\n")
            except urllib.error.URLError as exc:
                print(f"Reset failed: {exc}\n")
            continue

        try:
            result = ask(base_url, session_id, question, args)
        except urllib.error.HTTPError as exc:
            print(f"Server error {exc.code}: {exc.read().decode('utf-8', 'replace')}\n")
            continue
        except urllib.error.URLError as exc:
            print(f"Cannot reach API: {exc.reason}\n")
            continue

        if result.get("rewritten_question"):
            print(f"[searched as: {result['rewritten_question']}]")
        print(f"\nBot> {result.get('answer', '')}\n")

    print("Goodbye!")
    return 0


if __name__ == "__main__":
    sys.exit(main())

