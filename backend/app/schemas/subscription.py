from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

AlertCategory = Literal[
    "crash",
    "gunshot",
    "glass_breaking",
    "screaming",
    "emergency_vehicle_siren",
    "tire_skidding",
    "abnormal_engine_noise",
]


class AlertSubscription(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email_enabled: bool = False
    include_simulations: bool = False
    event_types: set[AlertCategory] = Field(default_factory=set)  # empty selects all alert categories
