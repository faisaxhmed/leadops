"""Run the web API on 127.0.0.1: python -m leadops.api

The port comes from LEADOPS_API_PORT (default 8000); the address is fixed. Sync now
uses the real Gmail account, Claude models and a read-mode CRM server; execution and
reconciliation start a write-mode CRM server for each request.
"""

import logging
from datetime import timedelta

import uvicorn

from leadops import live
from leadops.actions import store
from leadops.api.app import Services, create_app
from leadops.api.security import local_hosts
from leadops.config import ApiSettings, ApprovalSettings, StoreSettings, SyncSettings

HOST = "127.0.0.1"


def main() -> None:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    db_path = StoreSettings().db_path.resolve()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    store.connect(db_path).close()  # create or migrate before serving
    sync = SyncSettings()
    port = ApiSettings().api_port
    services = Services(
        db_path=db_path,
        ttl=timedelta(hours=ApprovalSettings().approval_ttl_hours),
        open_tools=lambda: live.write_tools(db_path),
        inbox=live.list_enquiries,
        processor=live.Processor.from_settings,
        max_messages=sync.sync_max_messages,
        list_limit=sync.sync_list_limit,
    )
    uvicorn.run(
        create_app(services, hosts=local_hosts(port)),
        host=HOST,
        port=port,
        proxy_headers=False,
        server_header=False,
    )


if __name__ == "__main__":
    main()
