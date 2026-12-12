import sys

from veriledger.config import require_database_url
from veriledger.db import make_engine
from veriledger.demo.traffic import main, open_accounts

if sys.argv[1:] == ["accounts"]:  # open the demo's accounts and stop
    open_accounts(make_engine(require_database_url("VERILEDGER_DATABASE_URL")))
else:
    main()
