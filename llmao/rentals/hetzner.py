# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.

"""Hetzner's dedicated servers: the machines we rent by the month, as Robot lists them.

httpx only. One GET of the Robot webservice's server list
(https://robot.hetzner.com/doc/webservice/en.html, GET /server), with
basic auth. Robot has no API tokens, only a *webservice user*, made in
Robot under Settings, "Web service and app settings", which can call the
webservice and nothing else, with the account's full rights (Hetzner
documents no read-only form). providers.hetzner.api_key is that user
and its password as ``user:password``; the user looks like
``#ws+abc123``, so the value must be quoted in YAML or it is a comment
(validate_providers checks for the colon). A Hetzner *Cloud* API token
is a different product and cannot list dedicated servers. The allowance
is 200 requests an hour against our one a minute. Three failed logins
block the caller's address for ten minutes, so a wrong password shows on
/admin as a read that keeps failing: fix the config, do not retry by hand.

Robot knows the machine, not the GPU: a server is a ``product`` name
("GEX63"; "Server Auction" for one bought at auction), an address, a
datacenter and a status, with no hardware fields and no price.
providers.hetzner.products is the table that fills those in, one entry
per product we rent for the fleet (gpu, gpus, vram_gb, disk_gb,
eur_per_month), typed from Hetzner's order page. The table is also the
filter: the account holds servers that are not ours to serve from (a CPU
box bought at auction for another service), and a server whose product
is not in the table is not a fleet rental, so it is neither listed nor
probed as a rental nobody intends; it is logged once. The monthly EUR
price becomes the usd_per_hour the capacity figures sum (USD_PER_EUR,
HOURS_PER_MONTH): a planning figure, the invoice is the truth.
``paid_until`` is a billing marker, seen a week in the past on a server
that was up and not cancelled, so nothing is concluded from it.

A Hetzner box is bare metal running our container on the host network,
so a vLLM listen port is its own public port: the Rental's ``ports``
map each of VLLM_LISTEN_PORTS to itself, where Vast and RunPod report
the map. Its identity, the ``name`` the container sends as X-LLMAO-Host
and the fleet.hosts key, is its public IPv4 (LLMAO_HOST in the
rai_worker env file), so a Hetzner rental matches its server by name
and by address alike; the Robot server number is the Rental's ``id``.

The box's life, and what each stage looks like here. A box is rented,
with its IPv4, and handed to Infra, who set up RAID1 across the two
NVMe drives and the base Puppet configuration; then handed back to RAI,
who add the rai_worker class to its node yaml, which Puppet applies
(driver, container toolkit, a reboot, the image, the container); then
it runs until the rental is cancelled, which keeps it to the end of the
paid period. Robot reports it from the first day: ``status`` "in
process" while Hetzner sets it up, "ready" from then on, cancelled or
not, so the lifecycle stage is not in the API. To llmao: a listed box
with no fleet.hosts row is a rental nobody intends (Work needed, where
an admin approves it once Puppet has it serving); a row whose server
is never reached is a box still with Infra or still installing; a
reached server is the running stage; ``cancelled`` is the ending, said
in the label. Since Robot's "ready" is a machine that is on, it is this
module's "running", the Rental vocabulary's word; "in process" is kept
as Hetzner says it, and reads as the finding on a rental nobody intends.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from box import Box

from llmao.intent import VLLM_LISTEN_PORTS
from llmao.rentals import Listing, Rental, price

if TYPE_CHECKING:
    import httpx

_LOGGER = logging.getLogger(__name__)

HETZNER_SERVERS_URL = "https://robot-ws.your-server.de/server"

# Where an admin finds the servers. Robot's page per server has no
# documented URL; the server number on the row is what to look for there.
HETZNER_CONSOLE_URL = "https://robot.hetzner.com/server"

# A monthly EUR price as the hourly USD figure the capacity page sums.
# Approximate on purpose: the rate moves, the invoice is in EUR, and the
# figure is for planning. Change the rate here when it drifts far.
USD_PER_EUR = 1.17
HOURS_PER_MONTH = 365.25 * 24 / 12

# The servers already said to be no fleet rental (by number), so each is
# logged once per process, not once a minute.
_NOT_OURS: set[str] = set()


def usd_per_hour(eur_per_month: Any) -> float | None:
    """A product's monthly EUR price as USD an hour, to the cent, or None when the table gives none."""
    eur = price(eur_per_month)
    return eur and round(eur * USD_PER_EUR / HOURS_PER_MONTH, 2)


def rentals_from_body(body: Any, *, products: Box) -> Box:
    """server number → Rental: where it is, its status, its product's hardware and price from ``products``.

    ``body`` is GET /server's list of ``{"server": {...}}`` objects. Every
    server whose ``product`` has an entry in ``products`` is a Rental,
    whatever its status; the others are not ours to serve from (module
    docstring) and are left out. ``host`` and ``name`` are both
    ``server_ip``, ``id`` is ``server_number`` as a string, ``status`` is
    "running" for Robot's "ready" and Robot's own word otherwise,
    ``label`` is the product, with "cancelled" added when it is.
    ``ports`` map each vLLM listen port to itself. The hardware and price
    are the product's entry.
    """
    rentals = Box()
    for item in body if isinstance(body, list) else []:
        server = item.get("server") if isinstance(item, dict) else None
        if not isinstance(server, dict) or not server.get("server_number"):
            continue
        number = str(server["server_number"])
        product = str(server.get("product") or "").strip()
        entry = products.get(product)
        if entry is None:
            if number not in _NOT_OURS:
                _NOT_OURS.add(number)
                _LOGGER.info(
                    "hetzner: server %s is a %r, not in providers.hetzner.products; not a fleet rental", number, product
                )
            continue
        address = str(server.get("server_ip") or "").strip()
        status = str(server.get("status") or "").strip().lower()
        label = product + (", cancelled" if server.get("cancelled") else "")
        rentals[number] = Rental(
            provider="Hetzner",
            id=number,
            label=label,
            url=HETZNER_CONSOLE_URL,
            usd_per_hour=usd_per_hour(entry.get("eur_per_month")),
            host=address,
            name=address,
            status="running" if status == "ready" else status,
            ports=Box({str(port): port for port in VLLM_LISTEN_PORTS}),
            gpu=str(entry.get("gpu") or product),  # the table's word for the card, else the product's name
            gpus=int(entry.get("gpus") or 1),
            vram_gb=price(entry.get("vram_gb")),
            disk_gb=price(entry.get("disk_gb")),
        )
    return rentals


async def fetch(api_key: str, *, client: httpx.AsyncClient, products: Box) -> Listing:
    """What Robot reports about our servers, as one Listing: the provider's entry point for the ListingReader.

    ``api_key`` is ``user:password`` and ``products`` the table of what we
    serve from (validate_providers checked both).
    """
    user, _, password = api_key.partition(":")
    resp = await client.get(
        HETZNER_SERVERS_URL,
        auth=(user, password),
        headers={"Accept": "application/json"},
        timeout=30.0,
    )
    resp.raise_for_status()
    return Listing("Hetzner", rentals_from_body(resp.json(), products=products))
