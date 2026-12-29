"""Isolated FFmpeg encoder. RVF1 carries complete images and explicit media PTS."""
import argparse
import json
import struct
import sys

HEADER=struct.Struct('<IIQQII')
MAGIC=0x52564631
MAGIC_PRIME=0x52564632


def read_exact(handle,size,allow_eof=False):
    result=bytearray()
    while len(result)<size:
        part=handle.read(size-len(result))
        if not part:
            if allow_eof and not result:return None
            raise EOFError('truncated RVF1 record')
        result.extend(part)
    return bytes(result)


def main():
    from .ffmpeg import FFmpegVideoWriter
    parser=argparse.ArgumentParser();parser.add_argument('--config',required=True)
    config=json.loads(parser.parse_args().config)
    writer=None
    if config.get('hardware','auto')!='software':
        from ..platforms.board import current_board
        board=current_board()
        if board is not None:
            writer=board.create_video_writer(**config)
    if writer is None:
        writer=FFmpegVideoWriter(**config)
    print(json.dumps({**writer.report(),'ready':True}),flush=True)
    while True:
        head=read_exact(sys.stdin.buffer,HEADER.size,True)
        if head is None:break
        magic,size,pts,duration,width,height=HEADER.unpack(head)
        if magic not in (MAGIC,MAGIC_PRIME) or not 0<size<=32*1024*1024 or (width,height)!=(writer.width,writer.height):
            raise ValueError('invalid RVF1 frame')
        payload=read_exact(sys.stdin.buffer,size)
        if magic==MAGIC_PRIME:
            writer.prime(payload)
            continue
        writer.write(payload,pts,duration)
        if writer.frames_in==1 or writer.frames_in%30==0:
            print(json.dumps(writer.report()),flush=True)
    print(json.dumps({**writer.close(),'closed':True}),flush=True)


if __name__=='__main__':
    try:main()
    except Exception as exc:
        print(f'{type(exc).__name__}: {exc}',file=sys.stderr,flush=True)
        raise SystemExit(1)
