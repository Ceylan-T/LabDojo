# Move an empty plate in LabWorld

Move the empty plate `P1` from `bench.start` into the tray of `clariostar_2`. Leave it there.
You can preview the route with `{"action":{"command":"path","carrier":"P1","to":"clariostar_2.tray"}}`.
Use the same fields with `"command":"transfer"` to perform the move. Check the receipt before submitting.

Submit `{"submit":{"carrier":"P1","to":"clariostar_2.tray"}}` once the plate is in the tray.
The host checks the actual plate position. A route preview or a stop at `dock.clariostar_2` leaves the tray empty.
