"""How much one account can use.

Everyone has the same limits today. They are only there to keep one picture's checks inside
one worker run. When there are plans, decide here from the account which limits apply:
walking_routes.py asks for them each time a route is added, and the page hides what is full.
A lower limit never removes routes that are already there.
"""

from dataclasses import dataclass

from .store import TokenRecord


@dataclass(frozen=True)
class Limits:
    routes: int  # over all cameras
    routes_per_camera: int  # each one is compared with every new picture from the camera


def limits_for(account: TokenRecord) -> Limits:
    return Limits(routes=20, routes_per_camera=5)
