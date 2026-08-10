import json
import logging
from typing import Any, TextIO

from ogn.client import AprsClient
from ogn.parser import parse, AprsParseError

Beacon = dict[str, Any]

# APRS-IS servers only require a callsign, not real auth, for read-only access.
aprs_user = "N0CALL"

# Area filter syntax: a/lat1/lon1/lat2/lon2 (north/west/south/east bounding box).
# This box covers roughly Birmingham down to the south coast of England.
aprs_filter = "a/52.2/-1.6/50.9/1.4"

# JSON Lines: one JSON object per beacon, appended as it arrives. Unlike a
# single JSON array, this can be appended to without rewriting the file and
# stays valid even if the process is killed mid-stream.
output_path = "data/beacons.jsonl"


def format_status(beacon: Beacon) -> str:
    timestamp = beacon.get("timestamp")
    version = beacon.get("version", "?")
    platform = beacon.get("platform", "?")
    cpu_load = beacon.get("cpu_load", 0.0)
    free_ram = beacon.get("free_ram", 0)
    total_ram = beacon.get("total_ram", 0)
    ntp_error = beacon.get("ntp_error", 0.0)
    rt_crystal_correction = beacon.get("rt_crystal_correction", 0.0)
    voltage = beacon.get("voltage", 0.0)
    amperage = beacon.get("amperage", 0.0)
    senders_visible = beacon.get("senders_visible", 0)
    senders_total = beacon.get("senders_total", 0)
    # latency isn't cast to a number by the parser, so it can be a raw
    # string (e.g. "5s") - keep it as-is rather than formatting as float.
    latency = beacon.get("latency", "?")
    rec_crystal_correction = beacon.get("rec_crystal_correction", 0.0)
    rec_crystal_correction_fine = beacon.get("rec_crystal_correction_fine", 0.0)
    rec_input_noise = beacon.get("rec_input_noise", 0.0)
    senders_signal = beacon.get("senders_signal", 0.0)
    senders_messages = beacon.get("senders_messages", 0)
    good_senders_signal = beacon.get("good_senders_signal", 0.0)
    good_senders = beacon.get("good_senders", 0)
    good_and_bad_senders = beacon.get("good_and_bad_senders", 0)
    user_comment = beacon.get("user_comment", "")

    return (
        f"Status message: {timestamp} {version} {platform} "
        f"CPU load={cpu_load:.2f}% RAM={free_ram}/{total_ram}MB "
        f"NTP error={ntp_error:.2f}s RTC correction={rt_crystal_correction:.2f}ppm "
        f"Voltage={voltage:.2f}V Amperage={amperage:.2f}A "
        f"Senders visible={senders_visible} Total senders={senders_total} "
        f"Latency={latency} Receiver correction={rec_crystal_correction:.2f}ppm "
        f"Fine correction={rec_crystal_correction_fine:.2f}ppm Input noise={rec_input_noise:.2f}dB "
        f"Senders signal={senders_signal:.2f}dB Senders messages={senders_messages} "
        f"Good senders signal={good_senders_signal:.2f}dB Good senders={good_senders} "
        f"Good and bad senders={good_and_bad_senders} Comment='{user_comment}'"
    )


def format_position(beacon: Beacon) -> str:
    name = beacon.get("name", "?")
    beacon_type = beacon.get("beacon_type", "?")
    latitude = beacon.get("latitude", 0.0)
    longitude = beacon.get("longitude", 0.0)
    altitude = beacon.get("altitude", 0.0)
    track = beacon.get("track", 0)
    ground_speed = beacon.get("ground_speed", 0.0)
    climb_rate = beacon.get("climb_rate", 0.0)
    receiver_name = beacon.get("receiver_name", "?")

    return (
        f"{name} ({beacon_type}) "
        f"lat={latitude:.5f} lon={longitude:.5f} alt={altitude:.1f}m "
        f"track={track} speed={ground_speed:.2f}km/h climb={climb_rate:.2f}m/s "
        f"receiver={receiver_name}"
    )


def format_weather(beacon: Beacon) -> str:
    wind_direction = beacon.get("wind_direction", 0)
    wind_speed = beacon.get("wind_speed", 0.0)
    wind_speed_peak = beacon.get("wind_speed_peak", 0.0)
    temperature = beacon.get("temperature", 0.0)
    humidity = beacon.get("humidity", 0.0)
    barometric_pressure = beacon.get("barometric_pressure", 0.0)

    return (
        f"  weather: wind={wind_direction}deg {wind_speed:.1f}km/h "
        f"(gust {wind_speed_peak:.1f}km/h) temp={temperature:.1f}C "
        f"humidity={humidity:.0%} pressure={barometric_pressure}"
    )


def format_comment(beacon: Beacon) -> str:
    return f"Comment message: {beacon.get('comment', '')}"


def format_server(beacon: Beacon) -> str:
    server_name = beacon.get("server", "?")
    server_version = beacon.get("version", "?")
    server_timestamp = beacon.get("timestamp")
    server_ip = beacon.get("ip_address", "?")
    server_port = beacon.get("port", "?")

    return (
        f"Server message: {server_name} v{server_version} "
        f"timestamp={server_timestamp} ip={server_ip} port={server_port}"
    )


def process_beacon(raw_message: str, jsonl_file: TextIO) -> None:
    # Server keepalive/status lines start with "#" and aren't APRS packets, so
    # there's nothing to parse - just echo them.
    if raw_message.startswith("#"):
        print(raw_message)
        return

    try:
        # parse() turns the raw APRS text line into a dict of decoded fields.
        beacon: Beacon = parse(raw_message)
    except AprsParseError as e:
        print(f"Error parsing message: {e}")
        return

    # beacon can contain datetime objects (e.g. "timestamp"), which json
    # can't serialize natively - default=str converts anything it doesn't
    # recognize (datetimes included) to its string form instead of raising.
    jsonl_file.write(json.dumps(beacon, default=str) + "\n")
    jsonl_file.flush()

    # Beacons can be position reports, weather-station updates, receiver
    # status, server banners, or plain comments - dispatch to the formatter
    # for that kind, since each pulls a different set of fields.
    aprs_type = beacon["aprs_type"]

    if aprs_type == "status":
        print(format_status(beacon))
    elif aprs_type in ("position", "position_weather"):
        print(format_position(beacon))
        # position_weather beacons carry weather-station readings on top of
        # the usual position fields - print those as a separate line.
        if aprs_type == "position_weather":
            print(format_weather(beacon))
    elif aprs_type == "comment":
        print(format_comment(beacon))
    elif aprs_type == "server":
        print(format_server(beacon))


def main() -> None:
    logging.basicConfig(level=logging.INFO)

    client = AprsClient(aprs_user=aprs_user, aprs_filter=aprs_filter)
    client.connect()

    try:
        # "a" (append) so re-running the script doesn't clobber earlier data.
        with open(output_path, "a", encoding="utf-8") as jsonl_file:
            # run() blocks, calling process_beacon() for every line received.
            # autoreconnect=True keeps the client alive across dropped
            # connections. Extra kwargs (jsonl_file) are forwarded straight
            # through to process_beacon() on every call.
            client.run(callback=process_beacon, autoreconnect=True, jsonl_file=jsonl_file)
    except KeyboardInterrupt:
        print("\nStopping...")
    finally:
        client.disconnect()


if __name__ == "__main__":
    main()
