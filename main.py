#!/usr/bin/env python3
"""Show every FanSync device on an account, then print changes as they happen.

    FANSYNC_EMAIL=you@example.com FANSYNC_PASSWORD=... python main.py
"""

import asyncio
import logging
import os

from open_fansync import DeviceChangeEvent, FanSyncClient


async def main() -> None:
    email = os.environ["FANSYNC_EMAIL"]
    password = os.environ["FANSYNC_PASSWORD"]

    async with FanSyncClient(email, password) as client:
        for listed in (await client.list_devices()).data:
            device = (await client.get_device(listed.device)).data
            print(f"{listed.properties.displayName} ({device.profile.esh.model}): {device.status}")

        def on_change(event: DeviceChangeEvent) -> None:
            print(f"{event.data.device}: {event.data.changes.status}")

        client.subscribe(on_change)
        print("Watching for changes; press Ctrl-C to stop.")
        await asyncio.Event().wait()


if __name__ == "__main__":
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "WARNING"))
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
