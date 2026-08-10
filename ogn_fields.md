Here's every field parse() can produce, based on parse.py. The set depends on aprs_type, which is one of:

**APRS Type**
position
position_weather
status
server
comment


**Always present**
raw_message — the original APRS text line
reference_timestamp — timestamp used to resolve the packet's partial time
aprs_type — which message kind this is


**Position Type (aircraft/tracker location report)**
beacon_type — device category (flarm, flarm, fanet, tracker, naviter, pilot_aware, receiver, etc., from the dstcall mapping)
name — the sender's callsign/ID
dstcall — raw APRS destination call
receiver_name — station that received it (if via present)
relay — relaying station, if the packet was relayed
latitude, longitude
symboltable, symbolcode — APRS map symbol
timestamp — position timestamp
track — heading in degrees
ground_speed — km/h
altitude — meters
climb_rate — m/s
turn_rate — deg/s
reserved
address_type
aircraft_type
no-tracking — stealth "no tracking" flag
stealth — stealth mode flag
address — device hex address
real_address — original hex address (if address was obfuscated)
signal_quality — dB
signal_power
error_count
frequency_offset — kHz
gps_quality
flightlevel
software_version
hardware_version
user_comment — any unparsed trailing text


**position_weather type (position + weather station data — same fields as position, plus:)**
wind_direction
wind_speed — km/h
wind_speed_peak — gust, km/h
temperature — °C
rainfall_1h — mm
rainfall_24h — mm
humidity — fraction (0–1)
barometric_pressure


**status type (receiver/station status beacon)**
timestamp
version
platform
cpu_load
free_ram, total_ram
ntp_error, rt_crystal_correction
voltage, amperage
cpu_temp
senders_visible, senders_total
latency
rec_crystal_correction, rec_crystal_correction_fine
rec_input_noise
senders_signal, senders_messages
good_senders_signal, good_senders, good_and_bad_senders
user_comment

**server type (login banner comments from the APRS-IS server itself)**
version, timestamp, server, ip_address, port

**comment type**
comment