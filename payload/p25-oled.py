#!/usr/bin/env python3
"""P25/YSF OLED status via the existing MMDVM-Host MQTT display channel."""
import argparse
import configparser
import json
import logging
from pathlib import Path
import queue
import random
import socket
import threading
import time

from PIL import Image, ImageDraw, ImageFont
import paho.mqtt.client as mqtt

MAGIC = b'OL1'
INIT = bytes.fromhex('AE D5 80 A8 3F D3 00 40 8D 14 20 02 A1 C8 DA 12 81 7F D9 F1 DB 40 A4 A6 AF')
FONT = '/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf'
YSF_TOPIC = 'ysf-gateway/json'
P25_TOPIC = 'p25-gateway/json'
# Each bridge reply also lands in MMDVM-Host's 256-byte Nextion buffer, which logs
# "Serial data buffer overflow" whenever it fills, so keep bridge traffic low.
# A failed check-in or write re-initializes the panel at once; the periodic full
# refresh only repairs a panel that lost its state without the bridge noticing.
REFRESH_SECONDS = 1800
HEARTBEAT_SECONDS = 30


class OLED:
    def __init__(self, mqtt_client, topic):
        self.client = mqtt_client
        self.topic = topic
        self.acks = queue.Queue(maxsize=32)
        self.sequence = random.randrange(256)
        self.previous = [None] * 8

    def acknowledge(self, payload):
        if len(payload) == 5 and payload[:3] == MAGIC:
            try:
                self.acks.put_nowait(payload[3:])
            except queue.Full:
                pass

    def transfer(self, packets):
        # One page is at most five commands and under 200 bytes on the UART.
        # Keep the modem queue bounded while removing four MQTT round trips.
        if not 1 <= len(packets) <= 5:
            raise ValueError('invalid OLED batch length')
        while not self.acks.empty():
            self.acks.get_nowait()
        pending = set()
        for control, data in packets:
            if control is not None and not 1 <= len(data) <= 32:
                raise ValueError('invalid OLED packet length')
            self.sequence = (self.sequence + 1) % 256
            packet = MAGIC + bytes((self.sequence,))
            if control is not None:
                packet += bytes((control,)) + data
            pending.add(self.sequence)
            result = self.client.publish(self.topic, packet, qos=0, retain=False)
            if result.rc != mqtt.MQTT_ERR_SUCCESS:
                raise OSError('MQTT display publish failed')
        deadline = time.monotonic() + 2.0
        while pending and time.monotonic() < deadline:
            try:
                seq, status = self.acks.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty:
                break
            if seq in pending:
                if status:
                    raise OSError(f'OLED bridge status {status} (1=I2C error, 2=invalid, 3=busy)')
                pending.remove(seq)
        if pending:
            raise OSError('No OLED bridge acknowledgement')

    def probe(self):
        self.transfer([(None, b'')])

    def initialize(self):
        self.probe()
        self.transfer([(0, INIT)])
        self.previous = [None] * 8

    def show(self, image):
        for page in range(8):
            pixels = bytes(sum(int(bool(image.getpixel((x, page * 8 + bit)))) << bit
                               for bit in range(8)) for x in range(128))
            previous = self.previous[page]
            if pixels == previous:
                continue
            if previous is None:
                start, end = 0, 128
            else:
                changed = [i for i, pair in enumerate(zip(previous, pixels)) if pair[0] != pair[1]]
                start, end = changed[0], changed[-1] + 1
            commands = [(0, bytes((0xB0 + page, start & 0x0f, 0x10 | (start >> 4))))]
            commands.extend((0x40, pixels[offset:min(offset + 32, end)])
                            for offset in range(start, end, 32))
            self.transfer(commands)
            self.previous[page] = pixels


class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.call = None
        self.deadline = 0
        self.ysf_room = None
        self.p25_tg = None

    def event(self, payload, topic=''):
        try:
            message = json.loads(payload)
            with self.lock:
                if topic == YSF_TOPIC:
                    link = message.get('link') or {}
                    if link.get('action') in ('linking', 'relinking'):
                        self.ysf_room = str(link.get('reflector') or '').strip() or None
                    elif link.get('action') in ('unlinked', 'failed'):
                        self.ysf_room = None
                    return
                if topic == P25_TOPIC:
                    link = message.get('link') or {}
                    if link.get('action') in ('linking', 'relinking') and isinstance(link.get('talkgroup'), int):
                        self.p25_tg = str(link['talkgroup'])
                    elif link.get('action') in ('unlinked', 'failed'):
                        self.p25_tg = None
                    return
                mode = 'YSF' if 'YSF' in message else 'P25'
                event = message.get(mode, {})
                action = event.get('action')
                if action in ('start', 'late_entry'):
                    direction = 'RX' if event.get('source') == 'rf' else 'TX'
                    if mode == 'YSF':
                        room = str(event.get('reflector') or '').strip() or self.ysf_room or 'Not linked'
                        self.call = ('YSF', direction, str(event.get('src_callsign') or '?'),
                                     room, f"DG-ID {event.get('dg-id', 0)}")
                    else:
                        self.call = ('P25', direction, str(event.get('src_info') or event.get('src_id') or '?'),
                                     str(event.get('dst_id', '?')), event.get('group') == 'yes')
                    self.deadline = time.monotonic() + 120
                elif action in ('end', 'lost') and self.call and self.call[0] == mode:
                    self.call = None
        except (ValueError, TypeError, AttributeError):
            logging.debug('Ignored invalid host event')

    def snapshot(self):
        with self.lock:
            return (self.call if time.monotonic() < self.deadline else None), (self.ysf_room, self.p25_tg)


def render(args, call, fonts, links=(None, None)):
    ysf_room, p25_tg = links
    small, large = fonts
    image = Image.new('1', (128, 64))
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, 127, 15), fill=1)
    modes = '+'.join(m for m, on in (('P25', args.p25), ('YSF', args.ysf)) if on) or 'RF'
    draw.text((3, 0), (call[0] + '  ' + call[1]) if call else modes + '  IDLE', font=large, fill=0)
    if call and call[0] == 'YSF':
        _, direction, station, room, dgid = call
        lines = [station[:17], room[:17], dgid]
    elif call:
        _, direction, station, destination, group = call
        lines = [station[:17], ('TG ' if group else 'ID ') + destination,
                 args.room if group and destination == args.talkgroup else args.callsign]
    else:
        lines = [args.callsign + '  ' + args.frequency]
        if args.p25:
            tg = p25_tg or args.talkgroup
            lines.append('TG ' + tg + (' ' + args.room if tg == args.talkgroup else ''))
        if args.ysf:
            lines.append('YSF ' + (ysf_room or 'not linked'))
        lines.append(args.ip)
    step = 15 if len(lines) <= 3 else 12
    for index, line in enumerate(lines):
        draw.text((2, 17 + index * step), line[:18], font=small, fill=1)
    return image


def local_ip(target='192.0.2.10'):
    try:
        socket.inet_aton(target)
    except OSError:
        target = '192.0.2.1'
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            # Connect selects the route and local address without sending a packet.
            sock.connect((target, 41000))
            return sock.getsockname()[0]
    except OSError:
        return 'IP unavailable'


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', default='/etc/p25-hotspot/MMDVM-Host.ini')
    parser.add_argument('--broker')
    parser.add_argument('--prefix')
    parser.add_argument('--callsign')
    parser.add_argument('--frequency')
    parser.add_argument('--settings', default='/etc/p25-hotspot/settings.json')
    parser.add_argument('--talkgroup')
    parser.add_argument('--room')
    parser.add_argument('--ip')
    parser.add_argument('--preview', help='write an idle screen PNG and exit')
    args = parser.parse_args()
    config = configparser.ConfigParser(interpolation=None)
    config.read(args.config)
    try:
        settings = json.loads(Path(args.settings).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        settings = {}
    args.talkgroup = args.talkgroup or str(settings.get('tg', '40046'))
    args.room = args.room or str(settings.get('tg_name', 'NEK-Local'))
    args.p25 = bool(settings.get('p25_enabled', True))
    args.ysf = bool(settings.get('ysf_enabled', False))
    reflector = str(settings.get('reflector_host', '192.0.2.10'))
    args.broker = args.broker or config.get('MQTT', 'Host', fallback='127.0.0.1')
    args.prefix = args.prefix or config.get('MQTT', 'Name', fallback='host')
    args.callsign = args.callsign or config.get('General', 'Callsign', fallback='N0CALL')
    tx_hz = config.getint('Modem', 'TXFrequency', fallback=444455000)
    args.frequency = args.frequency or f'{tx_hz / 1_000_000:.6f}'.rstrip('0').rstrip('.')
    fixed_ip = args.ip
    args.ip = fixed_ip or local_ip(reflector)
    fonts = (ImageFont.truetype(FONT, 11), ImageFont.truetype(FONT, 13))
    if args.preview:
        room = str(settings.get('ysf_startup') or '').upper() or None
        render(args, None, fonts, (room, None)).resize((512, 256)).save(args.preview)
        return
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    state = State()
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id='wyse-p25-oled')
    display = OLED(client, args.prefix + '/display-in')
    connected = threading.Event()

    def on_connect(client, userdata, flags, reason_code, properties):
        if reason_code == 0:
            client.subscribe([(args.prefix + '/json', 0), (args.prefix + '/display-out', 0), (YSF_TOPIC, 0), (P25_TOPIC, 0)])
            connected.set()

    def on_disconnect(client, userdata, flags, reason_code, properties):
        connected.clear()

    def on_message(client, userdata, message):
        # Only the gateways' link state is wanted from retained messages.
        if message.retain and message.topic not in (YSF_TOPIC, P25_TOPIC):
            return
        if message.topic.endswith('/display-out'):
            display.acknowledge(message.payload)
        else:
            state.event(message.payload, message.topic)

    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.on_message = on_message
    client.connect_async(args.broker, 1883, 30)
    client.loop_start()
    refresh_at = 0
    heartbeat_at = 0
    last_view = None
    try:
        while True:
            if not connected.wait(2):
                refresh_at = 0
                continue
            try:
                call, links = state.snapshot()
                now = time.monotonic()
                if refresh_at == 0 or (now >= refresh_at and call is None):
                    display.initialize()
                    refresh_at = time.monotonic() + REFRESH_SECONDS
                    heartbeat_at = time.monotonic() + HEARTBEAT_SECONDS
                    args.ip = fixed_ip or local_ip(reflector)
                    last_view = None
                    logging.info('OLED bridge acknowledged initialization')
                elif now >= heartbeat_at:
                    display.probe()
                    heartbeat_at = time.monotonic() + HEARTBEAT_SECONDS
                    args.ip = fixed_ip or local_ip(reflector)
                view = (call, args.ip, links)
                if view != last_view:
                    display.show(render(args, call, fonts, links))
                    last_view = view
                time.sleep(0.05)
            except (OSError, ValueError) as error:
                logging.warning('%s; retrying in 10 seconds', error)
                refresh_at = 0
                time.sleep(10)
    finally:
        client.disconnect()
        client.loop_stop()


if __name__ == '__main__':
    main()
