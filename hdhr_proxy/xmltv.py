import copy
import logging
import re
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from typing import Dict, Iterable, Optional, Set, Tuple

from .http_utils import decode_http_body
from .m3u_parser import M3UChannel

logger = logging.getLogger(__name__)


class XMLTVData:
    def __init__(self, raw_xml: str, filtered_xml: str, source: str, matched_ids: Optional[Set[str]] = None):
        self.raw_xml = raw_xml
        self.filtered_xml = filtered_xml
        self.source = source
        self.matched_ids = matched_ids or set()


def load_xmltv(xmltv_file: Optional[str], xmltv_url: Optional[str], channel_map: Dict[str, M3UChannel]) -> Optional[XMLTVData]:
    source = ""
    raw_xml = ""
    if xmltv_url:
        source = xmltv_url
        raw_xml = _fetch_xmltv_url(xmltv_url)
    elif xmltv_file:
        source = xmltv_file
        raw_xml = _read_xmltv_file(xmltv_file)
    else:
        return None

    filtered_xml, matched_ids = _filter_xmltv(raw_xml, channel_map)
    return XMLTVData(raw_xml=raw_xml, filtered_xml=filtered_xml, source=source, matched_ids=matched_ids)


def _fetch_xmltv_url(url: str) -> str:
    logger.info("Fetching XMLTV guide from URL: %s", url)
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "VirtualHDHR/1.0",
            "Accept": "application/xml,text/xml,*/*",
            "Accept-Encoding": "gzip",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = resp.read()
            headers = resp.headers
    except urllib.error.HTTPError as exc:
        logger.error("XMLTV guide fetch failed (HTTP %s) for URL: %s", exc.code, url)
        raise
    except urllib.error.URLError as exc:
        logger.error("XMLTV guide fetch failed (%s) for URL: %s", exc.reason, url)
        raise
    return decode_http_body(data, headers=headers, name=url, context="remote XMLTV guide").decode(
        "utf-8-sig", errors="replace"
    )


def _read_xmltv_file(path: str) -> str:
    logger.info("Reading XMLTV guide from file: %s", path)
    with open(path, "rb") as f:
        data = f.read()
    return decode_http_body(data, name=path, context="local XMLTV guide").decode(
        "utf-8-sig", errors="replace"
    )


def _filter_xmltv(raw_xml: str, channel_map: Dict[str, M3UChannel]) -> Tuple[str, Set[str]]:
    wanted_ids = {channel.tvg_id.strip() for channel in channel_map.values() if getattr(channel, "tvg_id", "").strip()}

    try:
        root = ET.fromstring(raw_xml)
    except ET.ParseError as exc:
        logger.warning("Unable to parse XMLTV guide; serving raw XML only: %s", exc)
        return raw_xml, set()

    display_name_map = _build_display_name_map(root)
    xml_ids = {channel.attrib.get("id", "").strip() for channel in root.findall("channel")}
    guide_by_xmltv_id: Dict[str, List[Tuple[str, M3UChannel]]] = {}
    unmatched_channels: List[Tuple[str, M3UChannel]] = []
    for guide_number, channel in channel_map.items():
        xmltv_id = _pick_xmltv_channel_id(channel, xml_ids, display_name_map)
        if xmltv_id:
            guide_by_xmltv_id.setdefault(xmltv_id, []).append((guide_number, channel))
        else:
            unmatched_channels.append((guide_number, channel))

    matched_ids = set(guide_by_xmltv_id.keys())
    if not matched_ids:
        if not wanted_ids:
            logger.info("XMLTV guide loaded without filtering because no channels expose tvg-id values.")
        else:
            logger.warning("XMLTV guide did not match any playlist channels; serving raw XML only.")
        return raw_xml, set()

    filtered_root = ET.Element(root.tag, root.attrib)
    emitted_channel_ids: Set[str] = set()
    programme_nodes: List[ET.Element] = []
    for child in list(root):
        tag = _local_name(child.tag)
        if tag == "channel":
            xmltv_id = child.attrib.get("id", "").strip()
            if xmltv_id in matched_ids:
                copied = copy.deepcopy(child)
                existing_lcns = {
                    (node.text or "").strip()
                    for node in list(copied)
                    if _local_name(node.tag) == "lcn"
                }
                has_icon = any(_local_name(node.tag) == "icon" for node in list(copied))
                for guide_number, ch in guide_by_xmltv_id.get(xmltv_id, ()):
                    if guide_number not in existing_lcns:
                        lcn_el = ET.SubElement(copied, "lcn")
                        lcn_el.text = guide_number
                        existing_lcns.add(guide_number)
                    if not has_icon and getattr(ch, "tvg_logo", ""):
                        ET.SubElement(copied, "icon", {"src": ch.tvg_logo})
                        has_icon = True
                filtered_root.append(copied)
                emitted_channel_ids.add(xmltv_id)
        elif tag == "programme" and child.attrib.get("channel", "").strip() in matched_ids:
            programme_nodes.append(copy.deepcopy(child))

    for guide_number, ch in unmatched_channels:
        stub_id = (getattr(ch, "tvg_id", "") or "").strip() or guide_number
        if stub_id in emitted_channel_ids:
            stub_id = guide_number
        if stub_id in emitted_channel_ids:
            continue
        emitted_channel_ids.add(stub_id)
        stub = ET.SubElement(filtered_root, "channel", {"id": stub_id})
        display_name = ET.SubElement(stub, "display-name")
        display_name.text = (getattr(ch, "name", "") or "").strip() or guide_number
        lcn_el = ET.SubElement(stub, "lcn")
        lcn_el.text = guide_number
        if getattr(ch, "tvg_logo", ""):
            ET.SubElement(stub, "icon", {"src": ch.tvg_logo})

    for prog in programme_nodes:
        filtered_root.append(prog)

    filtered_xml = ET.tostring(filtered_root, encoding="unicode")
    if not filtered_xml.lstrip().startswith("<?xml"):
        filtered_xml = '<?xml version="1.0" encoding="UTF-8"?>\n' + filtered_xml
    logger.info("Filtered XMLTV guide to %s matched channels.", len(matched_ids))
    return filtered_xml, matched_ids


def resolve_channel_xmltv_ids(raw_xml: str, channel_map: Dict[str, M3UChannel]) -> Dict[str, str]:
    try:
        root = ET.fromstring(raw_xml)
    except ET.ParseError:
        return {}
    display_name_map = _build_display_name_map(root)
    xml_ids = {channel.attrib.get("id", "").strip() for channel in root.findall("channel")}
    resolved: Dict[str, str] = {}
    for guide_number, channel in channel_map.items():
        xmltv_id = _pick_xmltv_channel_id(channel, xml_ids, display_name_map)
        if xmltv_id:
            resolved[guide_number] = xmltv_id
    return resolved


def _resolve_xmltv_channel_ids(root: ET.Element, channel_map: Dict[str, M3UChannel]) -> Set[str]:
    display_name_map = _build_display_name_map(root)
    xml_ids = {channel.attrib.get("id", "").strip() for channel in root.findall("channel")}
    matched_ids: Set[str] = set()
    for channel in channel_map.values():
        xmltv_id = _pick_xmltv_channel_id(channel, xml_ids, display_name_map)
        if xmltv_id:
            matched_ids.add(xmltv_id)
    return matched_ids


def _build_display_name_map(root: ET.Element) -> Dict[str, str]:
    display_name_map: Dict[str, str] = {}
    for channel in root.findall("channel"):
        xmltv_id = (channel.attrib.get("id") or "").strip()
        if not xmltv_id:
            continue
        display_names = []
        for node in channel.findall("display-name"):
            if node.text:
                display_names.append(node.text.strip())
        for name in display_names:
            display_name_map.setdefault(name, xmltv_id)
            normalized = _normalize_channel_name(name)
            if normalized:
                display_name_map.setdefault(normalized, xmltv_id)
    return display_name_map


def _pick_xmltv_channel_id(channel: M3UChannel, xml_ids: Set[str], display_name_map: Dict[str, str]) -> Optional[str]:
    tvg_id = (getattr(channel, "tvg_id", "") or "").strip()
    if tvg_id and tvg_id in xml_ids:
        return tvg_id

    candidates = [
        (getattr(channel, "tvg_name", "") or "").strip(),
        (getattr(channel, "name", "") or "").strip(),
    ]
    for candidate in candidates:
        if not candidate:
            continue
        if candidate in display_name_map:
            return display_name_map[candidate]
        normalized = _normalize_channel_name(candidate)
        if normalized and normalized in display_name_map:
            return display_name_map[normalized]
    return None


def _normalize_channel_name(value: str) -> str:
    text = value.lower().strip()
    text = re.sub(r"\s*\([^)]*\)\s*$", "", text)
    text = text.replace("&", "and")
    # Keep Unicode letters/digits (including CJK) so Chinese channel names do
    # not collapse into an empty string and collide with every other channel.
    text = re.sub(r"[^\w]+", "", text, flags=re.UNICODE)
    return text


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]
