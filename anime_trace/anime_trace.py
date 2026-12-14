import io
import mimetypes
import re
from time import gmtime
from time import strftime
from typing import Tuple, Any, Type

from aiohttp import ClientError
from PIL import Image, UnidentifiedImageError
from mautrix.errors import MatrixResponseError
from mautrix.types import (
    MessageType,
    EventID,
    ContentURI,
    TextMessageEventContent,
    MediaMessageEventContent,
    MessageEventContent,
    Format,
    VideoInfo,
    ThumbnailInfo
)
from mautrix.util.config import BaseProxyConfig, ConfigUpdateHelper
from maubot import Plugin, MessageEvent
from maubot.handlers import command

from .resources.datastructures import MessageData


class Config(BaseProxyConfig):
    def do_update(self, helper: ConfigUpdateHelper) -> None:
        helper.copy("preview_size")
        helper.copy("api_key")
        helper.copy("mute")
        helper.copy("cut_borders")
        helper.copy("max_results")


class AnimeTraceBot(Plugin):
    size_limit = 25000000  # 25 MB
    api_url = "https://api.trace.moe/search?anilistInfo"
    api_me = "https://api.trace.moe/me"
    headers = {
        "User-Agent": "AnimeTraceBot/1.2.6"
    }

    async def start(self) -> None:
        await super().start()
        self.config.load_and_update()
        if self._get_cut_borders():
            self.api_url += "&cutBorders"
        if self.config.get("api_key", ""):
            self.headers["x-trace-key"] = self.config["api_key"]

    @command.new(
        name="trace",
        help="Trace back the scene from an anime screenshot",
        require_subcommand=False,
        arg_fallthrough=False,
        msgtypes=[MessageType.TEXT, MessageType.IMAGE, MessageType.VIDEO]
    )
    @command.argument("query", pass_raw=True, required=False, matches=r"(https?://\S+)")
    async def trace(self, evt: MessageEvent, query: Tuple[str, Any]) -> None:
        await evt.mark_read()

        # Get ID of the message user replied to
        event_id = evt.content.get_reply_to()
        if not event_id and not query and evt.content.msgtype == MessageType.TEXT:
            help_msg = (
                "> **Usage:**  \n"
                "> In reply to the message that contains a screenshot or link to a screenshot: "
                "`!trace`  \n"
                "> In a message that contains a link to a screenshot: `!trace <link>`  \n"
                "> In a message that contains a screenshot as an attachment: `!trace`  \n"
                "> To check the search quota and limit: `!trace quota`"
            )
            await evt.reply(help_msg)
            return

        media_ext_url, media_url, content_type = await self._extract_media_url(evt, event_id, query)

        if media_ext_url:
            try:
                await self._validate_external_url(media_ext_url)
                trace_json = await self._trace_by_external_url(media_ext_url)
            except ValueError as e:
                await evt.reply(f"> File validation failed - {e}")
                return
            except ClientError as e:
                await evt.reply(f"> {e}")
                return
        elif media_url:
            try:
                data = await self._get_matrix_media(media_url)
                trace_json = await self._trace_by_media(data, content_type)
            except ClientError as e:
                await evt.reply(f"> {e}")
                return
        else:
            await evt.reply("> No media found for analysis.")
            return
        msg_data = await self._prepare_message_content(trace_json)
        message = await self._prepare_message(msg_data)
        if message:
            await evt.reply(message, extra_content={"m.url_previews": []})
        else:
            await evt.reply("> Couldn't find an anime based on the provided screenshot/video.")

    async def _extract_media_url(
        self,
        evt: MessageEvent,
        event_id: EventID,
        query: Tuple[str, Any]
    ) -> Tuple[str, str, str]:
        """
        Extracts the image from matrix message
        :param evt: user's message
        :param event_id: ID of the message user replied to
        :param query: user's message content
        :return: external image URL if user requested to analyze a link, and two empty strings;
        empty string, matrix content URL and content type of matrix URL if user requested
        to analyze an attachment
        """
        media_external_url = ""
        media_url = ""
        content_type = ""
        # User requested to analyze the content of the message
        # with the ID obtained in the previous step
        if event_id:
            # Get message for analysis
            message: MessageEvent = await self.client.get_event(
                room_id=evt.room_id,
                event_id=event_id
            )
            if message.content.msgtype == MessageType.TEXT:
                media_external_url = re.search(r"(https?://\S+)", message.content.body, re.I)
                media_external_url = media_external_url.group(1) if media_external_url else ""
            else:
                media_url = message.content.url
                content_type = message.content.info.mimetype
        # User requested to analyze the content of their own message
        else:
            if evt.content.msgtype == MessageType.TEXT:
                if query:
                    media_external_url = query[0]
            else:
                media_url = evt.content.url
                content_type = evt.content.info.mimetype
        return media_external_url, media_url, content_type

    async def _trace_by_external_url(self, media_url: str) -> Any:
        """
        Query the API with external image URL
        :param media_url: external image URL
        :return: API response
        """
        # Send request as a link
        params = {
            "url": media_url
        }
        try:
            response = await self.http.get(
                self.api_url,
                headers=self.headers,
                params=params,
                raise_for_status=True
            )
            response_json = await response.json()
            return response_json
        except ClientError as e:
            self.log.error(f"Connection to trace.moe API failed: {e}")
            raise ClientError("Connection to trace.moe API failed.") from e

    async def _validate_external_url(self, media_url: str) -> None:
        """
        Validate the external image URL. Checks size limit and content type.
        :param media_url: external image URL
        :raises Exception: if the size of an image is too big or content type
         is not of image or video types
        """
        # Check the headers for size and type
        headers = {"User-Agent": "WhatsApp/2"}
        try:
            res = await self.http.head(media_url, headers=headers, raise_for_status=True)
            content_type = res.content_type if res.content_type is not None else "unknown"
            content_length = res.content_length if res.content_length is not None else 0
        except ClientError as e:
            self.log.error(f"Connection failed during checks of image from external URL: {e}")
            raise ClientError(f"Connection to {media_url} failed.") from e

        # Verify if content conforms trace.moe requirements
        if not content_type.startswith(("image/", "video/")):
            self.log.error(f"External file type not supported: {content_type}")
            raise ValueError(f"External file type not supported: {content_type}")
        if content_length > self.size_limit:
            formatted_length = f"{content_length:,}".replace(",", " ")
            formatted_limit = f"{self.size_limit:,}".replace(",", " ")
            self.log.error(f"External image size too big: {formatted_length}")
            raise ValueError(
                f"External image size too big: {formatted_length} bytes (max {formatted_limit})"
            )

    async def _get_matrix_media(self, media_url: str) -> bytes:
        """
        Download media file from matrix
        :param media_url: url to download media from
        :return: media file
        :raises Exception: if download failed
        """
        try:
            return await self.client.download_media(ContentURI(media_url))
        except (ValueError, ClientError) as e:
            self.log.error(f"Media download from Matrix server failed: {e}")
            raise ClientError("Media download from Matrix server failed.") from e

    async def _trace_by_media(self, data: bytes, content_type: str) -> str:
        """
        Query the API with internal matrix image URL
        :param data: image data
        :param content_type: image type
        :return: API response
        :raises Exception: if request to API failed
        """
        # Send media file to trace.moe
        headers = self.headers.copy()
        headers["Content-Type"] = content_type
        try:
            response = await self.http.post(
                self.api_url,
                data=data,
                headers=headers,
                raise_for_status=True
            )
            response_json = await response.json()
            return response_json
        except ClientError as e:
            self.log.error(f"Connection to trace.moe API failed: {e}")
            raise ClientError("Connection to trace.moe API failed.") from e

    async def _prepare_message_content(self, data: Any) -> MessageData:
        """
        Prepare the message content
        :param data: JSON API response
        :return: message data to be embedded in the final message
        """
        body = ""
        html = ""
        video_url = ""
        image_url = ""
        if data["error"]:
            self.log.error(f"{data["error"]}")
        elif len(data["result"]) > 0:
            result = data["result"][0]
            video_url = result["video"]
            image_url = result["image"]
            html += "<blockquote>"

            # Titles
            html += await self._get_titles(
                result["anilist"]["title"]["romaji"],
                result["anilist"]["title"]["english"],
                result["anilist"]["id"]
            )
            body += await self._get_titles(
                result["anilist"]["title"]["romaji"],
                result["anilist"]["title"]["english"],
                result["anilist"]["id"],
                False
            )

            # AniList, MyAnimeList links
            html += await self._get_al_mal_links(
                result["anilist"]["id"],
                result["anilist"]["idMal"]
            )
            body += await self._get_al_mal_links(
                result["anilist"]["id"],
                result["anilist"]["idMal"],
                False
            )

            # Alternative titles
            html += await self._get_alternative_titles(result["anilist"]["synonyms"])
            body += await self._get_alternative_titles(result["anilist"]["synonyms"], False)

            # Similarity, filename, episode, time
            html += await self._get_match_data(result)
            body += await self._get_match_data(result, False)

            # Other results
            max_results = self._get_max_results()
            if len(data["result"]) > 1 and max_results > 1:
                html += (
                    "<p><details>"
                    "<summary><b>Other results:</b></summary>"
                )
                body += "> **Other results:**  \n"
                end = min(max_results, len(data["result"]))
                for i in range(1, end):
                    html += await self._get_other_result(data["result"][i], i)
                    body += await self._get_other_result(data["result"][i], i, False)
                html += "</details></p>"

            # Footer
            html += (
                "<p><b><sub>Results from trace.moe</sub></b></p>"
                "</blockquote>"
            )
            body += "> **Results from trace.moe**"

        return MessageData(
            html=html,
            body=body,
            video_url=video_url,
            image_url=image_url
        )

    async def _get_link(self, url: str, text: str, is_html: bool = True) -> str:
        """
        Return a link as HTML or Markdown
        :param url: address
        :param text: displayed text
        :param is_html: True for HTML, False for Markdown
        :return: formatted link
        """
        # HTML
        if is_html:
            return f"<a href=\"{url}\">{text}</a>"

        # Markdown
        return f"[{text}]({url})"

    async def _get_titles(
        self,
        title_ro: str,
        title_en: str,
        al_id: int,
        is_html: bool = True
    ) -> str:
        """
        Get title section of formatted message
        :param title_ro: Romaji title
        :param title_en: English title
        :param al_id: Anilist ID
        :param is_html: True for HTML, False for Markdown
        :return: Formatted title section
        """

        url = f"https://anilist.co/anime/{al_id}"
        result = ""

        # HTML
        if is_html:
            result += f"{await self._get_link(url, f"<h3>{title_ro}</h3>")}"
            if title_en:
                result += f"<blockquote><b>English title:</b> {title_en}</blockquote>"
            return result

        # Markdown
        result = f"> ### {await self._get_link(url, title_ro, False)}  \n>  \n"
        if title_en:
            result += f"> > **English title:** {title_en}  \n>  \n"
        return result

    async def _get_al_mal_links(self, al_id: int, mal_id: int, is_html: bool = True) -> str:
        """
        Return links section of formatted message
        :param al_id: AniList ID
        :param mal_id: MyAnimeList ID
        :param is_html: True for HTML, False for Markdown
        :return: Links section
        """
        if not mal_id:
            return ""

        al_url = f"https://anilist.co/anime/{al_id}"
        mal_url = f"https://myanimelist.net/anime/{mal_id}"
        result = ""

        # HTML
        if is_html:
            result += (
                "<blockquote>"
                f"{await self._get_link(al_url, "AniList")}, "
                f"{await self._get_link(mal_url, "MyAnimeList")}"
                "</blockquote>"
            )
            return result

        # Markdown
        result += (
            f"> > {await self._get_link(al_url, "AniList", False)}, "
            f"{await self._get_link(mal_url, "MyAnimeList", False)}"
            "  \n>  \n"
        )
        return result

    async def _get_alternative_titles(self, synonyms: list[str], is_html: bool = True) -> str:
        """
        Get alternative titles
        :param synonyms: list of synonyms
        :param is_html: True for HTML, False for Markdown
        :return: formatted alternative titles
        """
        if not synonyms:
            return ""

        # HTML
        if is_html:
            return (
                "<blockquote>"
                f"<b>Alternative titles:</b> {", ".join(synonyms)}"
                "</blockquote>"
            )

        # Markdown
        return f"> > **Alternative titles:** {", ".join(synonyms)}  \n>  \n"

    async def _get_match_data(self, data: Any, is_html: bool = True) -> str:
        """
        Get medatada of the main result
        :param data: raw data
        :param is_html: True for HTML, False for Markdown
        :return: Formatted metadata for the main result
        """
        result = ""
        episode = data["episode"] if data["episode"] else "-"
        tfrom = strftime("%H:%M:%S", gmtime(data["from"]))
        tto = strftime("%H:%M:%S", gmtime(data["to"]))

        # HTML
        if is_html:
            result += (
                f"<blockquote><b>Similarity:</b> {(data["similarity"] * 100):.2f}%</blockquote>"
                f"<blockquote><b>Filename:</b> {data["filename"]}</blockquote>"
                f"<blockquote><b>Episode:</b> {episode}</blockquote>"
                f"<blockquote><b>Time:</b> {tfrom} - {tto}</blockquote>"
            )
            return result

        # Markdown
        result += (
            f"> > **Similarity:** {(data["similarity"] * 100):.2f}%  \n>  \n"
            f"> > **Filename:** {data["filename"]}  \n>  \n"
            f"> > **Episode:** {episode}  \n>  \n"
            f"> > **Time:** {tfrom} - {tto}  \n>  \n"
        )
        return result

    async def _get_other_result(self, data: Any, number: int, is_html: bool = True) -> str:
        """
        Get data for other results
        :param data: raw data
        :param number: number of the result
        :param is_html: True for HTML, False for Markdown
        :return: Formatted data for the given result
        """
        result = ""
        tfrom = strftime("%H:%M:%S", gmtime(data["from"]))
        tto = strftime("%H:%M:%S", gmtime(data["to"]))
        al_url = f"https://anilist.co/anime/{data["anilist"]["id"]}"
        mal_url = ""
        if data["anilist"]["idMal"]:
            mal_url = f"https://myanimelist.net/anime/{data["anilist"]["idMal"]}"
        title_en = data["anilist"]["title"]["english"]
        title_ro = data["anilist"]["title"]["romaji"]
        title = title_en if title_en else title_ro

        # HTML
        if is_html:
            result += (
                "<blockquote>"
                f"{number}. {await self._get_link(al_url, title)}"
            )
            if mal_url:
                result += f" ({await self._get_link(mal_url, "MAL")})"
            result += (
                f" <b>S:</b> {(data["similarity"] * 100):.2f}%,"
                f"{(" <b>Ep:</b> " + str(data["episode"]) + ",") if data["episode"] else ""}"
                f" <b>T:</b> {tfrom} - {tto}"
                "</blockquote>"
            )
            return result

        # Markdown
        result += (
            f"> > {number}."
            f" {await self._get_link(al_url, title, False)}"
        )
        if mal_url:
            result += f" ({await self._get_link(mal_url, "MAL", False)})"
        result += (
            f" **S:** {(data["similarity"] * 100):.2f}%,"
            f"{(" **Ep:** " + str(data["episode"]) + ",") if data["episode"] else ""}"
            f" **T:** {tfrom} - {tto}  \n>  \n"
        )
        return result

    async def _prepare_message(self, msg_data: MessageData) -> MessageEventContent | None:
        """
        Prepares the final message for the user
        :param msg_data: MessageData object
        :return: message ready to be sent to the user
        """
        content = None
        video = None
        image = None
        video_type = None
        video_duration = 0
        image_type = None
        # Download preview data
        if msg_data.video_url:
            video, video_type, video_duration = await self._get_video_preview(msg_data.video_url)
            image, image_type = await self._get_preview_thumbnail(msg_data.image_url)

        # Prepare message content
        if video and image:
            width, height = await self.loop.run_in_executor(
                None,
                self._get_image_dimensions,
                image
            )
            try:
                video_extension = mimetypes.guess_extension(video_type)
                image_extension = mimetypes.guess_extension(image_type)
                video_uri = await self.client.upload_media(
                    data=video,
                    mime_type=video_type,
                    filename=f"anime-preview{video_extension}",
                    size=len(video))
                image_uri = await self.client.upload_media(
                    data=image,
                    mime_type=image_type,
                    filename=f"anime-preview-thumbnail{image_extension}",
                    size=len(image))
                content = MediaMessageEventContent(
                    format=Format.HTML,
                    formatted_body=msg_data.html,
                    url=video_uri,
                    body=msg_data.body,
                    filename=f"anime-preview{video_extension}",
                    msgtype=MessageType.VIDEO,
                    external_url=msg_data.video_url,
                    info=VideoInfo(
                        mimetype=video_type,
                        size=len(video),
                        duration=video_duration,
                        height=height,
                        width=width,
                        thumbnail_url=image_uri,
                        thumbnail_info=ThumbnailInfo(
                            mimetype=image_type,
                            size=len(image),
                            height=height,
                            width=width
                        )
                    )
                )
            except (ValueError, MatrixResponseError) as e:
                self.log.error(f"Error uploading video preview to Matrix server: {e}")
        if not content and msg_data.html:
            content = TextMessageEventContent(
                msgtype=MessageType.NOTICE,
                format=Format.HTML,
                body=msg_data.body,
                formatted_body=msg_data.html
            )
        return content

    async def _get_video_preview(self, url: str) -> Tuple[bytes, str, int]:
        """
        Download video preview
        :param url: video preview url
        :return: video preview, video type, video duration
        """
        params = {
            "size": self._get_preview_size()
        }
        if self._get_mute():
            url += "&mute"
        try:
            response = await self.http.get(
                url,
                headers=self.headers,
                params=params,
                raise_for_status=True
            )
            video_type = response.content_type
            video_start = float(response.headers.get("x-video-start", 0))
            video_end = float(response.headers.get("x-video-end", 0))
            video_duration = int((video_end - video_start) * 1000)
            video = await response.read()
        except ClientError as e:
            self.log.error(f"Error downloading video preview from API: {e}")
            return b"", "", 0
        return video, video_type, video_duration

    async def _get_preview_thumbnail(self, url: str) -> Tuple[bytes, str]:
        """
        Download preview thumbnail
        :param url: thumbnail url
        :return: thumbnail, image type
        """
        params = {
            "size": self._get_preview_size()
        }
        try:
            response = await self.http.get(
                url,
                headers=self.headers,
                params=params,
                raise_for_status=True
            )
            image_type = response.content_type
            image = await response.read()
        except ClientError as e:
            self.log.error(f"Error downloading video thumbnail from API: {e}")
            return b"", ""
        return image, image_type

    @trace.subcommand("quota", help="Check the search quota and limit")
    async def check_quota(self, evt: MessageEvent) -> None:
        await evt.mark_read()
        response = await self._get_quota()
        if not response:
            await evt.reply("> Connection to trace.moe API failed")
            return
        content = await self._prepare_message_quota(response)
        await evt.reply(content)

    async def _get_quota(self) -> Any:
        """
        Request quota and limit data from API
        :return: json response
        """
        try:
            response = await self.http.get(self.api_me, headers=self.headers, raise_for_status=True)
            return await response.json()
        except ClientError as e:
            self.log.error(f"Connection to trace.moe API failed: {e}")
            return None

    async def _prepare_message_quota(self, response: Any) -> TextMessageEventContent:
        """
        Prepare the quota message
        :param response: json response from API
        :return: formatted message response
        """
        body = (
            "> ### trace.moe quota  \n"
            f"> **Priority:** {response['priority']}  \n"
            f"> **Concurrency:** {response['concurrency']}  \n"
            f"> **Quota:** {response['quota']}  \n"
            f"> **Quota used:** {response['quotaUsed']}"
        )
        html = (
            "<blockquote>"
            "<h3>trace.moe quota</h3>"
            f"<p><b>Priority:</b> {response['priority']}"
            f"<br><b>Concurrency:</b> {response['concurrency']}"
            f"<br><b>Quota:</b> {response['quota']}"
            f"<br><b>Quota used:</b> {response['quotaUsed']}"
            "</p></blockquote>"
        )
        return TextMessageEventContent(
            msgtype=MessageType.NOTICE,
            format=Format.HTML,
            body=body,
            formatted_body=html
        )

    def _get_preview_size(self) -> str:
        """
        Get the preview size of the image from configuration
        :return: preview size parameter
        """
        base_preview_sizes = ["s", "m", "l"]
        size = self.config.get("preview_size", "m")
        if size in base_preview_sizes:
            return size
        return "m"

    def _get_mute(self) -> bool:
        """
        Get the mute status of preview video from configuration
        :return: mute status
        """
        base_mute = {
            "yes": True,
            "no": False
        }
        return base_mute.get(self.config.get("mute", "no"), base_mute["no"])

    def _get_cut_borders(self) -> bool:
        """
        Get information from configuration whether to cut borders of image sent to API
        :return: cut borders status
        """
        base_cut_borders = {
            "yes": True,
            "no": False
        }
        return base_cut_borders.get(self.config.get("cut_borders", "yes"), base_cut_borders["yes"])

    def _get_max_results(self) -> int:
        """
        Get the maximum number of results from configuration
        :return: maximum results number
        """
        try:
            max_results = int(self.config.get("max_results", 5))
            max_results = max(1, max_results)
        except ValueError:
            self.log.error("Incorrect 'max_results' config value. Setting default value of 5.")
            max_results = 5
        return max_results

    def _get_image_dimensions(self, image: bytes) -> Tuple[int, int]:
        """
        Examine image dimensions
        :param image: image data as bytes
        :return: Tuple with image width and height
        """
        try:
            img = Image.open(io.BytesIO(image))
            return img.width, img.height
        except (ValueError, TypeError, FileNotFoundError, UnidentifiedImageError) as e:
            self.log.error(f"Error reading image dimensions: {e}")
            # Return the default image dimensions for large previews
            return 640, 360

    @classmethod
    def get_config_class(cls) -> Type[BaseProxyConfig]:
        return Config
