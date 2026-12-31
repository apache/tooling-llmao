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

"""Hetzner Robot's server list → Rentals with their product's hardware (no live API)."""

import asyncio

import pytest
from box import Box

from llmao.fleet import Fleet, validate_fleet
from llmao.models import load_models
from llmao.rentals import hetzner
from llmao.rentals.hetzner import HETZNER_SERVERS_URL, rentals_from_body, usd_per_hour
from tests.test_fleet import EXAMPLE, FLEET_KNOBS

# GET /server as Robot answers it: one GEX63, one auction box, both up.
BODY = [
    {
        "server": {
            "server_ip": "203.0.113.30",
            "server_ipv6_net": "2001:db8:30::",
            "server_number": 2345678,
            "server_name": "",
            "product": "GEX63",
            "dc": "HEL1-DC2",
            "traffic": "unlimited",
            "status": "ready",
            "cancelled": False,
            "paid_until": "2026-11-30",
            "ip": ["203.0.113.30"],
            "subnet": [{"ip": "2001:db8:30::", "mask": "64"}],
            "linked_storagebox": None,
        }
    },
    {
        "server": {
            "server_ip": "203.0.113.31",
            "server_number": 2345679,
            "server_name": "auction-1",
            "product": "Server Auction",
            "dc": "FSN1-DC14",
            "status": "ready",
            "cancelled": False,
            "paid_until": "2026-11-30",
        }
    },
]

PRODUCTS = Box(GEX63=Box(gpu="RTX PRO 6000 Blackwell", vram_gb=96, disk_gb=1920, eur_per_month=999))


def test_a_server_is_a_rental_by_its_number_at_its_address():
    rental = rentals_from_body(BODY, products=PRODUCTS)["2345678"]
    assert (rental.provider, rental.id, rental.label) == ("Hetzner", "2345678", "GEX63")
    # The box's IPv4 is its name (LLMAO_HOST) and its address alike.
    assert rental.host == rental.name == "203.0.113.30"
    assert rental.running


def test_the_vllm_ports_are_their_own_public_ports():
    rental = rentals_from_body(BODY, products=PRODUCTS)["2345678"]
    assert rental.ports == {"8001": 8001, "8002": 8002, "8003": 8003}


def test_the_product_table_gives_the_hardware_and_the_price():
    rental = rentals_from_body(BODY, products=PRODUCTS)["2345678"]
    assert (rental.gpu, rental.gpus, rental.vram_gb, rental.disk_gb) == ("RTX PRO 6000 Blackwell", 1, 96, 1920)
    assert rental.usd_per_hour == usd_per_hour(999) == 1.6
    assert rental.hardware == "RTX PRO 6000 Blackwell x1, 96 GB, 1920 GB disk"


def test_a_server_of_a_product_not_in_the_table_is_no_fleet_rental(caplog):
    """The account holds a CPU box bought at auction for another service: not listed, not probed, said once."""
    hetzner._NOT_OURS.clear()
    with caplog.at_level("INFO", logger="llmao.rentals.hetzner"):
        assert list(rentals_from_body(BODY, products=PRODUCTS)) == ["2345678"]
        assert list(rentals_from_body(BODY, products=PRODUCTS)) == ["2345678"]
    assert caplog.text.count("server 2345679 is a 'Server Auction', not in providers.hetzner.products") == 1


def test_the_tables_word_for_the_card_is_optional():
    rental = rentals_from_body(BODY, products=Box(GEX63=Box(eur_per_month=999)))["2345678"]
    assert (rental.gpu, rental.vram_gb, rental.usd_per_hour) == ("GEX63", None, 1.6)


def test_robots_in_process_is_not_running_and_cancelled_is_said():
    body = [
        {"server": {"server_ip": "203.0.113.32", "server_number": 1, "product": "GEX63", "status": "in process"}},
        {
            "server": {
                "server_ip": "203.0.113.33",
                "server_number": 2,
                "product": "GEX63",
                "status": "ready",
                "cancelled": True,
            }
        },
    ]
    rentals = rentals_from_body(body, products=PRODUCTS)
    assert (rentals["1"].status, rentals["1"].running) == ("in process", False)
    assert (rentals["2"].label, rentals["2"].running) == ("GEX63, cancelled", True)


def test_a_body_that_is_not_the_list_is_no_rentals():
    assert rentals_from_body({"error": {"status": 401}}, products=PRODUCTS) == {}
    assert rentals_from_body([{"server": {"server_ip": "203.0.113.1"}}, "junk"], products=PRODUCTS) == {}


def test_fetch_uses_the_webservice_user_and_password_as_basic_auth():
    seen = Box()

    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return BODY

    class _Client:
        async def get(self, url, *, auth, headers, timeout):
            seen.update(url=url, auth=auth, accept=headers["Accept"])
            return _Resp()

    listing = asyncio.run(hetzner.fetch("#ws+abc:secret", client=_Client(), products=PRODUCTS))
    assert (seen.url, seen.auth, seen.accept) == (HETZNER_SERVERS_URL, ("#ws+abc", "secret"), "application/json")
    assert listing.provider == "Hetzner"
    assert list(listing.by_id) == ["2345678"]


def _cfg(hetzner_entry):
    fleet = {
        "hosts": {"203.0.113.30": [["gemma4-26b", 8001]]},
        "key": "test-fleet-key-xxxxxxxxxxxxxxxxxx",
        "vllm_api_salt": "test-vllm-salt-xxxxxxxxxxxxxxxxxx",
        **FLEET_KNOBS,
    }
    return Box({"fleet": fleet, "models_path": str(EXAMPLE), "providers": {"hetzner": hetzner_entry}})


def test_a_hetzner_account_takes_its_products_and_is_read_by_the_fleet():
    cfg = _cfg({"api_key": "#ws+abc:secret", "products": dict(PRODUCTS)})
    validate_fleet(cfg, models=load_models(EXAMPLE))
    fleet = Fleet.from_cfg(cfg, models=load_models(EXAMPLE))
    assert list(fleet.listing_reader.providers) == ["Hetzner"]
    assert fleet.listing_reader.providers.Hetzner.keywords == {"products": PRODUCTS}


def test_a_cloud_token_is_refused_as_the_hetzner_key():
    cfg = _cfg({"api_key": "F5" * 32, "products": dict(PRODUCTS)})
    with pytest.raises(ValueError, match=r"providers\.hetzner\.api_key must be the Robot webservice user"):
        validate_fleet(cfg, models=load_models(EXAMPLE))


@pytest.mark.parametrize("products", [None, {}, {"GEX63": "RTX PRO 6000"}])
def test_the_product_table_is_required_and_maps_each_product_to_a_mapping(products):
    entry = {"api_key": "#ws+abc:secret"}
    if products is not None:
        entry["products"] = products
    with pytest.raises(ValueError, match=r"providers\.hetzner\.products must map each product we serve from"):
        validate_fleet(_cfg(entry), models=load_models(EXAMPLE))


def test_only_hetzner_takes_products():
    cfg = _cfg({"api_key": "#ws+abc:secret", "products": dict(PRODUCTS)})
    cfg.providers.vast = {"api_key": "abc", "products": {}}
    with pytest.raises(ValueError, match=r"providers\.vast is a GPU host and takes only api_key, not products"):
        validate_fleet(cfg, models=load_models(EXAMPLE))
