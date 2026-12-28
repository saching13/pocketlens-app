"""Sign out every connected Claude app: python revoke_all.py [path to auth.db]"""

import os
import sys

from auth_store import AuthStore

if __name__ == "__main__":
    path = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("AUTH_DB", "/data/auth.db")
    if not os.path.exists(path):
        sys.exit(f"No sign-in file at {path}")
    print(f"Signed out {AuthStore(path).revoke_all()} connection(s).")
