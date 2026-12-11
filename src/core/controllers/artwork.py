import logging
from backend.shared.artwork import sized_artwork_url

from ..workers import Worker
from ..config import load_config


class ArtworkMixin:
    def download_artwork(self, item_data: dict):
        self.update_status_and_log(
            f"Downloading artwork for {item_data.get('name', 'item')}...", "info"
        )
        worker = Worker(self.download_artwork_worker, item_data)
        self.thread_pool.start(worker)

    def download_artwork_worker(self, item_data: dict):
        try:
            item_id = item_data.get("id")
            item_name = item_data.get("name", "Unknown")
            artwork_url = item_data.get("artworkUrl", "")

            if not artwork_url:
                raise ValueError("No artwork URL available")

            self.artwork_download_started.emit(item_id)

            config_data = load_config()
            cover_size = config_data.get("cover-size", "5000x5000")
            artwork_url = sized_artwork_url(artwork_url, cover_size)

            response = self.session.get(artwork_url, timeout=30)
            response.raise_for_status()

            artwork_data = response.content

            self.artwork_download_finished.emit(
                item_id, True, artwork_data.decode("latin1")
            )
            self.update_status_and_log(f"Artwork ready for {item_name}", "info")

        except Exception as e:
            error_msg = str(e)
            logging.error(f"Artwork download failed: {error_msg}")
            self.artwork_download_finished.emit(
                item_data.get("id", ""), False, error_msg
            )
            self.update_status_and_log(
                f"Failed to download artwork: {error_msg}", "error"
            )
