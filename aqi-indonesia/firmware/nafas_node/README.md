# Node firmware

One file, three sensors, one HTTP POST.

```
pms5003 ----+
mq-135  ----+--> ESP32 --> WiFi --> POST /api/ingest
dht11   ----+
```

## Flash it

1. Arduino IDE → Preferences → add the ESP32 board URL if you have not:
   `https://raw.githubusercontent.com/espressif/arduino-esp32/gh-pages/package_esp32_index.json`
2. Board Manager → install **esp32**.
3. Library Manager → install **DHT sensor library** (Adafruit) and
   **Adafruit Unified Sensor**.
4. Register the node on the server and copy its token:
   ```bash
   python3 tools/seed_nodes.py          # prints node_id / token pairs
   ```
5. `cp config.example.h config.h`, then fill in WiFi, server URL, node id, token.
6. Open `nafas_node.ino`, select **ESP32 Dev Module**, upload at 921600.
7. Serial monitor at **115200**. You should see:
   ```
   [pms] warm-up 30 s
   [wifi] connecting to ... ok, ip 192.168.1.42 rssi -63
   [data] pm2.5=12.4 pm10=19.8 mq=298 t=27.6 rh=64.0
   [post] 200 {"ok":true,...}
   ```

## Wiring, exactly

| Sensor | Pin | ESP32 | Note |
|---|---|---|---|
| PMS5003 | VCC | 5V (VIN) | 3.3 V will brown it out |
| PMS5003 | GND | GND | common ground with the ESP32 |
| PMS5003 | TX | GPIO 16 | → `Serial2` RX |
| PMS5003 | RX | GPIO 17 | → `Serial2` TX |
| PMS5003 | SET | 3V3 | continuous mode (or leave floating) |
| MQ-135 | VCC | 5V | it has a heater; expect ~150 mA |
| MQ-135 | GND | GND | |
| MQ-135 | AO | GPIO 34 | ADC1 only — ADC2 pins break when WiFi is on |
| DHT11 | VCC | 3V3 | 3.3 V for the module, not 5 V, if it is the bare part |
| DHT11 | DATA | GPIO 4 | 10 kΩ pull-up to 3V3 |
| DHT11 | GND | GND | |

Power budget: PMS5003 ~100 mA peak, MQ-135 heater ~150 mA, ESP32 ~120 mA
peak on transmit. **A 5 V / 1 A supply is the minimum**; a phone charger
rated 500 mA will reset the board whenever WiFi transmits.

## The MQ-135 honesty problem

It is a tin-dioxide sensor with a heater. It responds to CO₂, ammonia, NOx,
benzene, smoke, alcohol and humidity *all at once*. There is no way to tell from
one analogue pin which of those changed. So:

* the firmware sends **`mq135_raw`**, the ADC count, and never a "CO₂ ppm";
* the server shows it as `raw / baseline` — one number that means "how much
  more than clean air is this", not a concentration;
* it is not used in the air-quality index at all.

Calibrate it: run the node outdoors in clean air for 48 hours after first
power-on, then read the `mq135_raw` value it settles at. That is your baseline
(the seeded default is 250). If you move the node indoors, the baseline is wrong.

## If something is wrong

| Symptom | Likely cause |
|---|---|
| `[pms] no frame` | TX/RX swapped, or the sensor is on 3.3 V |
| `[dht] read failed` every time | missing pull-up, or a DHT22 selected as DHT11 |
| `[post] 401` | token does not match the node id on the server |
| `[post] -1` | wrong URL, port, or the server is not reachable from that WiFi |
| board reboots when posting | power supply too weak |
| readings all 0 | PMS5003 SET pin held low (it sleeps) |
