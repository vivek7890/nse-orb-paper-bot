"""Which credentials a run needs, decided in one place.

* Market data: the ``MARKET_DATA_BROKER``'s credentials are always required
  (it is called in paper mode too). Unset, it follows BROKER: fivepaisa ->
  5paisa, otherwise Angel One (``brokers.adapter.market_data_broker_from``).
* Orders: the ``BROKER``'s credentials are required only when orders could be
  sent, i.e. PAPER_TRADE=false. In paper mode orders are simulated and no
  order-broker API is called, so missing ones are reported, never fatal.

So, with MARKET_DATA_BROKER unset:

    BROKER=fivepaisa, PAPER_TRADE=true   -> FIVEPAISA_* only (no Angel One account needed)
    BROKER=fivepaisa, PAPER_TRADE=false  -> FIVEPAISA_*
    BROKER=angel_one, any mode           -> ANGEL_*

5paisa logs in with FIVEPAISA_TOTP_SECRET when it is set (automatic, preferred),
else with FIVEPAISA_ACCESS_TOKEN (pasted each morning); one of the two is required.

(The instrument master used to look up NSE tokens is a public download from
Angel One and needs no credentials.)
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Optional

from .adapter import DISPLAY_NAMES, market_data_broker_from, normalize_broker_name
from .fivepaisa.client import ACCESS_TOKEN_ENV, ENV_NAMES as FIVEPAISA_ENV_NAMES, TOTP_ENV, missing_fivepaisa_env

ANGEL_ENV = ("ANGEL_API_KEY", "ANGEL_CLIENT_CODE", "ANGEL_PIN", "ANGEL_TOTP_SECRET")
#: 5paisa: these five, plus FIVEPAISA_TOTP_SECRET (automatic login) or FIVEPAISA_ACCESS_TOKEN (daily token).
FIVEPAISA_ENV = tuple(FIVEPAISA_ENV_NAMES.values())
FIVEPAISA_LOGIN_ENV = (TOTP_ENV, ACCESS_TOKEN_ENV)
BROKER_ENV: dict[str, tuple[str, ...]] = {"angel_one": ANGEL_ENV, "fivepaisa": FIVEPAISA_ENV}
ORDER_BROKER_ENV = BROKER_ENV  # backwards-compatible name


def missing_env(env: Mapping[str, str], names: tuple[str, ...]) -> list[str]:
    return [n for n in names if not (env.get(n) or "").strip()]


def missing_broker_env(env: Mapping[str, str], broker: str) -> list[str]:
    """Missing credentials for ``broker``. For 5paisa, ``"FIVEPAISA_TOTP_SECRET or FIVEPAISA_ACCESS_TOKEN"``
    stands for the login when neither is set."""
    return missing_fivepaisa_env(env) if broker == "fivepaisa" else missing_env(env, BROKER_ENV[broker])


@dataclass(frozen=True)
class CredentialReport:
    broker: str
    market_data: str
    paper: bool
    market_data_missing: list[str]
    order_broker_missing: list[str]

    @property
    def order_broker_required(self) -> bool:
        return not self.paper

    @property
    def required(self) -> list[str]:
        names = list(BROKER_ENV[self.market_data])
        if self.order_broker_required:
            names += [n for n in BROKER_ENV[self.broker] if n not in names]
        return names

    @property
    def ok(self) -> bool:
        return not self.market_data_missing and not (self.order_broker_required and self.order_broker_missing)

    def error(self) -> str:
        parts = []
        if self.market_data_missing:
            parts.append(f"missing {', '.join(self.market_data_missing)}: market data comes from "
                         f"{DISPLAY_NAMES[self.market_data]} (MARKET_DATA_BROKER={self.market_data}), "
                         f"also in paper mode")
        if self.order_broker_required and self.order_broker_missing:
            extra = [n for n in self.order_broker_missing if n not in self.market_data_missing]
            if extra:
                parts.append(f"missing {', '.join(extra)}: needed by the order broker "
                             f"{DISPLAY_NAMES[self.broker]} when PAPER_TRADE=false")
        return "; ".join(parts)

    def order_broker_note(self) -> str:
        """Non-fatal note for paper mode; empty when the order broker's credentials are all set."""
        if not self.order_broker_missing:
            return ""
        return (f"{DISPLAY_NAMES[self.broker]} credentials not set ({', '.join(self.order_broker_missing)}); "
                f"not needed in paper mode")


def check_credentials(env: Mapping[str, str], broker: str, *, paper: bool,
                      market_data: Optional[str] = None) -> CredentialReport:
    """ValueError / NotImplementedError for unknown or planned brokers (BROKER or MARKET_DATA_BROKER)."""
    name = normalize_broker_name(broker)
    md = market_data_broker_from(env, name) if market_data is None else normalize_broker_name(market_data)
    return CredentialReport(name, md, paper, missing_broker_env(env, md), missing_broker_env(env, name))


__all__ = ["ANGEL_ENV", "FIVEPAISA_ENV", "FIVEPAISA_LOGIN_ENV", "missing_broker_env", "BROKER_ENV", "ORDER_BROKER_ENV", "CredentialReport", "check_credentials",
           "missing_env"]
