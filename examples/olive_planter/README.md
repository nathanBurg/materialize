# Olive tree planter

An olive tree planter made of four printed parts: the pot, an elevated drip tray, and a removable two-part twist valve (body and cap) that sits on the rim. The pot is 245 mm across the outside and 240 mm tall.

![Olive planter with its drip tray, and a close-up of the twist valve on the rim](preview.png)

## How it waters

Water enters through the barb on the valve. The valve's downward spout feeds the inner channel that runs around the rim, and 12 holes (2.8 mm) in that channel drip water near the outer edge of the soil, away from the trunk. The pot stands on six raised rails in the drip tray, which has a low overflow lip.

## Hose and watering system

The valve's barb connects to tubing with a **4 mm inner diameter and about 6.5 to 7 mm outer diameter**. The "Ø8 hose" note in the preview is the outer diameter of that tubing after it stretches over the barb, not the nominal size.

It works with any watering system that uses this tubing and has a timer to control how much water is dispensed. Turn the valve knob to adjust the flow rate: with the water off, screw the knob in clockwise, needle down, until it just seats, then turn it counterclockwise to increase the flow. Each of the 12 tick marks lifts the needle 0.25 mm. Open it at most 18 ticks (1.5 turns). There is no mechanical travel stop.

The default barb crest is 4.6 mm across. If your tubing fits better on a slightly smaller or larger barb, build the valve body with `--set crest=4.3` or `--set crest=4.9`.

## Safety

- Use a filtered, low-head (low-pressure) supply, not mains water pressure.
- Keep an independent upstream shutoff, and put the tray on a level surface that can take spills.
- Wet-test at low head before planting. Check for leaks and watch all 12 holes.
- Shut off the supply before lifting out the valve for cleaning.
- CAD checks establish fit and clearances only. Sealing, pull strength, and even water distribution need a physical test.

## Print and assemble

The original prints used PETG. Print the four parts separately with dry filament and supports off. Each part fits a 256 x 256 mm bed; centered, the pot and tray leave 5.5 mm on each side.

- Print the pot and tray upright.
- Stand the valve body on its keyed foot with the barb up, and check that the narrow foot sticks to the bed.
- Print the cap crown down with the needle up.

Lower the empty pot between the six stops on the tray and clear the drains. Slide the valve's keyed foot into the rim pocket with the spout over the inner channel. Support the valve while pushing the tubing over all three barb ridges, and secure the tubing separately so it cannot lift the valve. Keep soil below the drip holes.

## Check and build

Run from the repository root:

```sh
export MATERIALIZE_PRINTER=p1s

python -m materialize check examples/olive_planter/olive_pot.py
python -m materialize build examples/olive_planter/olive_pot.py --out jobs/olive_pot

python -m materialize check examples/olive_planter/olive_drip_tray.py
python -m materialize build examples/olive_planter/olive_drip_tray.py --out jobs/olive_drip_tray

python -m materialize check examples/olive_planter/irrigation_valve_body.py
python -m materialize build examples/olive_planter/irrigation_valve_body.py --out jobs/irrigation_valve_body

python -m materialize check examples/olive_planter/irrigation_valve_cap.py
python -m materialize build examples/olive_planter/irrigation_valve_cap.py --out jobs/irrigation_valve_cap

python -m materialize check examples/olive_planter/assembly.py
python -m materialize build examples/olive_planter/assembly.py --out jobs/olive_planter
python -m materialize view jobs/olive_planter
```

Use the individual part builds for printing and the assembly for viewing.
