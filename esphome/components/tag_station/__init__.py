"""Keep the memory of the tag on a PN5180 reader, for the tag station's API actions."""

import esphome.codegen as cg
import esphome.config_validation as cv
from esphome.components.pn5180 import CONF_PN5180_ID, PN5180
from esphome.const import CONF_ID

from esphome.components import pn5180

AUTO_LOAD = ["json"]
DEPENDENCIES = ["api", "pn5180"]

tag_station_ns = cg.esphome_ns.namespace("tag_station")
TagStation = tag_station_ns.class_("TagStation", cg.Component)

CONFIG_SCHEMA = cv.Schema(
    {
        cv.GenerateID(): cv.declare_id(TagStation),
        cv.GenerateID(CONF_PN5180_ID): cv.use_id(PN5180),
    }
).extend(cv.COMPONENT_SCHEMA)


async def to_code(config):
    var = cg.new_Pvariable(config[CONF_ID])
    await cg.register_component(var, config)
    await pn5180.register_listener(config, var)
