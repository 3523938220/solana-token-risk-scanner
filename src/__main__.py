import asyncio
import os
import sys

from .main import local_main, main

if __name__ == "__main__":
    if os.environ.get("APIFY_IS_AT_HOME") or os.environ.get("APIFY_LOCAL_STORAGE_DIR"):
        asyncio.run(main())
    else:
        sys.exit(local_main())
