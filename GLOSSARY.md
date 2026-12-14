# leviton-mcp

An MCP server that lets the owner's AI assistants control the lights and fans in one home and answer questions about its energy use. Leviton is the first brand it supports; the language here is brand-neutral on purpose.

## Devices

**Device**:
One controllable thing in the home that the server knows about. Every device has exactly one kind.
_Avoid_: switch, load, IotSwitch, endpoint

**Kind**:
What sort of thing a device controls: Light, Fan, Appliance or Open-flame appliance. It comes from the icon the owner chose for the device in the brand's own app, unless a kind override says otherwise.
_Avoid_: type, category, class, customType

**Kind override**:
The owner's correction of one device's kind, kept by the server and changeable through an assistant.
_Avoid_: mapping, reclassification, custom type

**Light**:
A device that controls lighting, either on/off or dimmable.
_Avoid_: lamp, bulb, dimmer, switch

**Fan**:
A ceiling fan with selectable speeds. An exhaust fan on a plain on/off control is an Appliance, not a Fan.
_Avoid_: fan controller, fan speed control

**Appliance**:
A device that controls something other than lighting or a ceiling fan, such as a fireplace or an exhaust fan. "The lights" never includes an appliance.
_Avoid_: other, misc, switch

**Open-flame appliance**:
An appliance that lights a flame when it is turned on, such as a gas fireplace. It is controlled like any other appliance, and "the appliances" includes it.
_Avoid_: dangerous device, protected device, fireplace (as the general term)

**Flame warning**:
The notice the server attaches when an open-flame appliance is turned on, which the assistant must pass on to the owner. It never blocks the command.
_Avoid_: safety check, confirmation, guard

**Room**:
A named part of the home that devices belong to. Each device is in one room.
_Avoid_: area, zone, group

**Occupancy**:
Whether a device with a motion sensor currently detects someone in its room: occupied or empty. Only some devices report it.
_Avoid_: motion, presence, motionOccupied

## Commands

**Command**:
A request that changes something in the home: turn a device on or off, set a light's brightness, set a fan's speed, or switch a metered circuit off or on.
_Avoid_: action, control call, write, patch

**Brightness**:
How bright a dimmable light is, as the 1 to 100 number the brand's app shows. Each light has its own allowed range.
_Avoid_: level, percent, dim level

**Speed**:
How fast a fan runs: low, medium, high or max.
_Avoid_: fan level, percent, brightness (the brand's own word for it)

**Target**:
What a command applies to: one named device, every device of one kind in a room, every device of one kind in the home, or one named circuit. A target never mixes kinds, and circuits are never grouped.
_Avoid_: group, selection, scope, scene

## History

**Change**:
One recorded moment when a device's state became different: on, off, a new brightness, a new speed, or a room becoming occupied or empty. It may have come from a command, a wall control, the brand's app or a schedule.
_Avoid_: event, activity, log entry, notification

**History**:
The changes the server has recorded, in order, for a limited time back.
_Avoid_: activity log, audit log, timeline

**Monitoring window**:
A stretch of time during which the server was connected and recording changes. Changes outside a monitoring window are not in the history.
_Avoid_: uptime, session, coverage

## Energy

**Panel**:
An electrical panel in the home whose energy use the server can read.
_Avoid_: load center, hub, LWHEM, breaker box

**Circuit**:
One breaker position in a panel and the wiring it feeds, known by the name the owner gave it.
_Avoid_: breaker, branch, channel

**Metered circuit**:
A circuit that measures its own energy use. Some metered circuits can also be switched off and on remotely. Most circuits are not metered and have no figures of their own.
_Avoid_: smart breaker, monitored circuit

**Handle**:
The lever on a circuit's breaker at the panel, moved by hand. Switching a circuit off remotely does not move it.
_Avoid_: switch, toggle, breaker position

**Remotely off**:
A circuit that was switched off through the brand's cloud. Its handle is still on, so it looks on at the panel.
_Avoid_: tripped, soft off, RemoteOFF

**Off at the panel**:
A circuit whose handle was moved to off by hand. It cannot be switched on remotely.
_Avoid_: manual off, ManualOFF

**Tripped**:
A circuit that a fault has switched off. It has to be reset at the panel before it carries power again.
_Avoid_: fault state, blown, SoftwareTrip

**Switch-off warning**:
The notice the server attaches whenever a request to switch a circuit off was sent, naming the circuit, which the assistant must pass on to the owner: power was or may have been cut, the circuit still looks on at its handle, and it is not safe to work on. It never blocks the command.
_Avoid_: confirmation, guard, lockout

**Whole home**:
All the electricity the home draws from the grid, measured where the supply enters the main panel. It is not the sum of the panels, because one panel can feed another.
_Avoid_: total, house total, grid CT

**Draw**:
The power being used at this moment, in watts, for the whole home or one metered circuit. It is as recent as the panel's last reported change.
_Avoid_: live power, load, demand, current (ambiguous with amps)

**Usage**:
Electricity consumed over a period, in kWh, together with what it cost at the owner's rate.
_Avoid_: consumption, energy data, readings
