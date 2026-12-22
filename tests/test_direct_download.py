import io
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from anime_watcher.downloader import download_authorized_file
from anime_watcher.organizer import move_exclusive


class Response(io.BytesIO):
    def __init__(self, payload, total=None, filename='Show.S01E01.mp4', url='https://example.com/video.mp4'):
        super().__init__(payload)
        self.url=url
        self.headers={'Content-Length':str(total if total is not None else len(payload)),
                      'Content-Disposition':f'attachment; filename="{filename}"'}

    def geturl(self):
        return self.url


class DirectDownloadTests(unittest.TestCase):
    def test_two_finishing_downloads_with_the_same_filename_keep_both_payloads(self):
        barrier = threading.Barrier(2)
        def complete_together(source, target):
            if target.name == "Show - S01E01.mp4":
                barrier.wait(timeout=5)
            move_exclusive(source, target)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def download(key):
                return download_authorized_file(f"https://example.com/{key}.mp4", root / key, root / "library")
            def respond(request, **kwargs):
                return Response(request.full_url.encode())
            with patch("urllib.request.urlopen", respond), patch("anime_watcher.downloader.probe_video_size", return_value=(1280,720)), \
                    patch("anime_watcher.organizer.move_exclusive", complete_together), ThreadPoolExecutor(2) as pool:
                results = list(pool.map(download, ("A", "B")))
            self.assertEqual(len({r.destination for r in results}), 2)
            self.assertEqual([r.destination.read_bytes() for r in results],
                             [b"https://example.com/A.mp4", b"https://example.com/B.mp4"])
            self.assertTrue(all(r.status == "moved" and not r.source.exists() for r in results))

    def test_empty_and_non_video_downloads_stay_out_of_the_library(self):
        for payload in (b"", b"<html>File expired</html>"):
            with self.subTest(payload=payload), tempfile.TemporaryDirectory() as tmp, \
                    patch("urllib.request.urlopen", return_value=Response(payload)), \
                    patch("anime_watcher.downloader.probe_video_size", return_value=(0,0)) as probe:
                root = Path(tmp)
                with self.assertRaisesRegex(ValueError, "empty file|video stream"):
                    download_authorized_file("https://example.com/video.mp4",root,root/"library")
                self.assertEqual(probe.call_count, int(bool(payload)))
                self.assertFalse((root/"library").exists())
                self.assertEqual((root/"Show.S01E01.mp4.part").read_bytes(), payload)

    def test_cancel_keeps_partial_and_does_not_import(self):
        cancel=threading.Event()
        with tempfile.TemporaryDirectory() as tmp,patch('urllib.request.urlopen',return_value=Response(b'x'*2000000)),patch('anime_watcher.downloader.organize_file') as organize:
            with self.assertRaisesRegex(RuntimeError,'cancelled'):
                download_authorized_file('https://example.com/video.mp4',tmp,Path(tmp)/'library',lambda *_:cancel.set(),cancel=cancel)
            self.assertGreater((Path(tmp)/'Show.S01E01.mp4.part').stat().st_size,0)
            organize.assert_not_called()

    def test_truncated_response_is_kept_as_partial(self):
        with tempfile.TemporaryDirectory() as tmp,patch('urllib.request.urlopen',return_value=Response(b'short',total=2000)),patch('anime_watcher.downloader.organize_file') as organize:
            with self.assertRaisesRegex(RuntimeError,'ended early'):
                download_authorized_file('https://example.com/video.mp4',tmp,Path(tmp)/'library')
            self.assertEqual((Path(tmp)/'Show.S01E01.mp4.part').read_bytes(),b'short')
            organize.assert_not_called()

    def test_server_filename_cannot_escape_download_directory(self):
        with tempfile.TemporaryDirectory() as tmp,patch('urllib.request.urlopen',return_value=Response(b'video',filename='../Show.S01E01.mp4')),patch('anime_watcher.downloader.organize_file') as organize, \
                patch('anime_watcher.downloader.probe_video_size',return_value=(1280,720)):
            folder=Path(tmp)/'download'
            download_authorized_file('https://example.com/video.mp4',folder,Path(tmp)/'library')
            self.assertEqual(organize.call_args.args[0],folder/'Show.S01E01.mp4')
            self.assertFalse((Path(tmp)/'Show.S01E01.mp4').exists())

    def test_credentials_and_non_http_redirects_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, 'username or password'):
                download_authorized_file('https://user:' + 'secret@' + 'example.com/video.mp4',tmp,Path(tmp)/'library')
            with patch('urllib.request.urlopen',return_value=Response(b'video',url='file:///C:/secret.mp4')):
                with self.assertRaisesRegex(ValueError,'HTTP'):
                    download_authorized_file('https://example.com/video.mp4',tmp,Path(tmp)/'library')


if __name__=='__main__':unittest.main()
