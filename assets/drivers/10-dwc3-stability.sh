#!/bin/sh
# Keep RV1126B dwc3 OTG/ADB stable: disable OTG Runtime PM autosuspend and
# lock gadget max_speed to high-speed (USB 2.0) to avoid SS/HS reset storms.
usb_pre_start_hook()
{
	[ -w /sys/devices/platform/21500000.usb/power/control ] && \
		echo on > /sys/devices/platform/21500000.usb/power/control 2>/dev/null || true
	[ -w "$USB_GADGET_DIR/max_speed" ] && \
		echo high-speed > "$USB_GADGET_DIR/max_speed" 2>/dev/null || true
}
