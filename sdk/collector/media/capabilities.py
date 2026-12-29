"""Capability inventory distinguishes compiled support from actual device probes."""
def inspect_codecs(backend='auto'):
    if backend=='auto':
        from ..platforms.board import current_board
        board=current_board()
        backend=board.storage_defaults().codec_backend if board is not None else 'ffmpeg'
    if backend=='mpp':
        from .mpp import probe
        try:
            executable,_,result=probe()
            return {'available':True,'backend':'mpp','worker':str(executable),**result}
        except Exception as exc:return {'available':False,'backend':'mpp','reason':str(exc)}
    try:
        import av
        encoders=[name for name in ('libx264','h264_nvenc','h264_qsv','h264_amf','h264_videotoolbox') if name in av.codecs_available]
        return {'available':True,'backend':'ffmpeg','binding':'PyAV','binding_version':av.__version__,
                'library_versions':av.library_versions,'compiled_encoders':encoders,
                'hardware_execution_verified':False,
                'selection':'hardware auto/required runs an active encoder probe; compiled names alone are not availability'}
    except ImportError as exc:return {'available':False,'backend':'ffmpeg','reason':str(exc)}
