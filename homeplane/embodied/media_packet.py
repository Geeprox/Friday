"""仅在单个采集包存活期间复用解码后的不可变字节。"""

import base64


class MediaPacket(dict):
    __slots__ = ('_decoded',)

    def __init__(self, packet):
        super().__init__(packet)
        self._decoded = {}

    def media(self, key):
        encoded = self[key]
        if type(encoded) is bytes:
            return encoded
        cached = self._decoded.get(key)
        if cached is not None and cached[0] is encoded:
            return cached[1]
        raw = base64.b64decode(encoded, validate=True)
        self._decoded[key] = encoded, raw
        return raw


def media_text(packet, key):
    """仅当原生视觉请求实际消费帧时转文本，并保留原图供同一包的其它消费者使用。"""
    value = packet.get(key)
    if isinstance(packet, MediaPacket) and type(value) is bytes:
        encoded = base64.b64encode(value).decode("ascii")
        packet._decoded[key] = encoded, value
        packet[key] = encoded
        return encoded
    return value


def media_bytes(packet, key):
    if isinstance(packet, MediaPacket):
        return packet.media(key)
    return base64.b64decode(packet[key], validate=True)


async def write_picture(writer, header, picture, limit):
    """头部独占一行。后续图像按精确字节数传送，不拼接成第二份大对象。"""
    if len(header) + len(picture) > limit:
        raise ValueError('picture_request_too_large')
    writer.write(header)
    if picture:
        writer.write(picture)
    await writer.drain()


def read_picture(reader, size, limit):
    if type(size) is not int or not 0 < size <= limit:
        raise ValueError('invalid_picture_length')
    picture = reader.read(size)
    if len(picture) != size:
        raise ValueError('truncated_picture')
    return picture
