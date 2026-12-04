# This class provides all information about Cyphal node.

from dataclasses import dataclass, field
from typing import Any, Deque, Optional

import datetime
import collections
import logging
import time
import numpy
import numpy.typing

import pycyphal.transport
import uavcan
import pycyphal
import uavcan.node
import uavcan.node.port


@dataclass
class NodeTime:
    time: datetime.timedelta
    days: int
    hours: int
    minutes: int
    seconds: int
    microseconds: int

    def __init__(self, timedelta: datetime.timedelta, days: int, hours: int, minutes: int, seconds: int):
        self.time = timedelta
        self.days = days
        self.hours = hours
        self.minutes = minutes
        self.seconds = seconds
        self.microseconds = timedelta.microseconds

    def __str__(self):
        return f"{self.days}d/{self.hours}h/{self.minutes}min/{self.seconds}s/{self.microseconds}µs"


@dataclass
class PublisherInfo:
    subject_id: int
    message_type: Optional[str] = None
    last_published_data: Optional[str] = None
    frequency_hz: Optional[float] = None
    last_published_time: Optional[datetime.datetime] = None
    publish_times: Deque[datetime.datetime] = field(default_factory=lambda: collections.deque(maxlen=10))


class NodeInfo:
    OFFLINE_THRESHOLD_S: float = 3.0

    def __init__(self, node_id: int):
        self.node_id = node_id
        self.unique_id = numpy.array([], dtype=numpy.uint8)
        self.uptime = None
        self.has_appeared = False
        self.last_seen: Deque[datetime.datetime] = collections.deque(maxlen=2)
        self.has_responded_to_getInfo = False
        self.has_disappeared = False
        self.has_published_port_list = False
        self.has_registered_ports = False
        # Set by main.register_nodes once its registers are read and its clients made. A node-ID
        # given a new NodeInfo (its device gone to another node-ID, or another device in its place)
        # is so unregistered again, for the next device there.
        self.registered = False
        self.has_subscribers = False
        self.subscriber_SubjectIDs: list[Any] = []
        self.has_publishers = False
        self.publisher_SubjectIDs: list[Any] = []
        self.has_clients = False
        self.client_ServiceIDs: list[Any] = []
        self.has_servers = False
        self.server_ServiceIDs: list[Any] = []
        self.publishers_info: dict[Any, Any] = {}
        self.last_info_time: Optional[datetime.datetime] = None      # last GetInfo answered
        self.last_info_attempt: Optional[datetime.datetime] = None   # last GetInfo sent
        self._last_seen_mono: float = 0.0
        # Until then (monotonic), Cynitor is losing frames, so a silent node is not called offline.
        self.silence_unreliable_until: float = 0.0

    def mark_appeared(self, first_seen: datetime.datetime):
        self.has_appeared = True
        self.first_seen = first_seen
        self.last_seen.append(first_seen)
        self.last_seen.append(first_seen)
        self._last_seen_mono = time.monotonic()
        self.has_disappeared = False

    def mark_seen(self, last_seen: datetime.datetime):
        self.last_seen.append(last_seen)
        self._last_seen_mono = time.monotonic()
        if self.has_disappeared:
            logging.info(f"Node {self.node_id} has reappeared.")
            self.first_seen = last_seen
            self.last_seen.append(last_seen)
        self.has_disappeared = False

    def set_info(self, get_info_response: uavcan.node.GetInfo_1_0.Response, transfer_from: pycyphal.transport.TransferFrom) -> None:
        self.has_responded_to_getInfo = True
        self.info_response = get_info_response
        self.transfer_from = transfer_from
        self._register_unique_id()

    def check_disappeared(self) -> bool:
        if not self.has_appeared:
            return False
        if time.monotonic() < self.silence_unreliable_until:
            return self.has_disappeared  # its heartbeats may be among the frames lost: silence proves nothing
        if time.monotonic() - self._last_seen_mono >= self.OFFLINE_THRESHOLD_S:
            self.has_disappeared = True
            return True
        return False

    def get_online_time(self) -> Optional[NodeTime]:
        if not self.has_appeared or self.check_disappeared():
            return None
        timedelta = self.last_seen[1] - self.first_seen
        days = timedelta.days
        hours = timedelta.seconds // 3600
        seconds_remainder = timedelta.seconds % 3600
        minutes = seconds_remainder // 60
        seconds = seconds_remainder % 60
        self._online_time = NodeTime(timedelta, days, hours, minutes, seconds)
        return self._online_time

    def get_offline_time(self) -> Optional[NodeTime]:
        if self.check_disappeared():
            timedelta = datetime.datetime.now() - self.last_seen[1]
            days = timedelta.days
            hours = timedelta.seconds // 3600
            seconds_remainder = timedelta.seconds % 3600
            minutes = seconds_remainder // 60
            seconds = seconds_remainder % 60
            self._offline_time = NodeTime(timedelta, days, hours, minutes, seconds)
            return self._offline_time
        return None

    def set_port_list(self, port_list: uavcan.node.port.List_1_0):
        self.has_published_port_list = True
        self.port_list = port_list
        self._register_ids()

    def _subject_ids(self, subject_id_list, kind: str) -> list:
        """Subject-IDs in a uavcan.node.port.SubjectIDList union.

        Nodes send a sparse list when they have few ports and a bitmask when
        they have many; both mean the same. ``total`` ("every subject") has no
        list to give, so it yields none, as before.
        """
        sparse = subject_id_list.sparse_list
        if sparse is not None:
            return list(sparse) if sparse.size > 0 else []
        mask = subject_id_list.mask
        if mask is not None:
            return [int(subject_id) for subject_id in numpy.flatnonzero(mask)]
        logging.debug(f"Node {self.node_id} {kind} all subjects")
        return []

    def _register_publisher_ids(self) -> None:
        if self.has_published_port_list:
            publishers = self._subject_ids(self.port_list.publishers, "publishes")
            if publishers:
                self.has_publishers = True
                for subject_id in publishers:
                    logging.debug(f"Node {self.node_id} has a publisher with Subject-ID {subject_id}")
                    self.publisher_SubjectIDs.append(subject_id)
                    value = getattr(subject_id, "value", subject_id)
                    self.publishers_info[value] = PublisherInfo(subject_id=value)
            else:
                self.has_publishers = False
        else:
            self.has_publishers = False

    def _register_subscriber_ids(self) -> None:
        if self.has_published_port_list:
            subscribers = self._subject_ids(self.port_list.subscribers, "subscribes to")
            if subscribers:
                self.has_subscribers = True
                for subject_id in subscribers:
                    logging.debug(f"Node {self.node_id} has a subscriber with Subject-ID {subject_id}")
                    self.subscriber_SubjectIDs.append(subject_id)
            else:
                logging.debug(f"Node {self.node_id} has no subscribers.")
                self.has_subscribers = False
        else:
            self.has_subscribers = False

    def _register_client_ids(self) -> None:
        if self.has_published_port_list:
            clients = self.port_list.clients.mask
            for service_id in range(0, clients.size):
                if clients[service_id]:
                    self.has_clients = True
                    logging.debug(f"Node {self.node_id} has a client with Service-ID {service_id}")
                    self.client_ServiceIDs.append(service_id)
        else:
            self.has_clients = False

    def _register_server_ids(self) -> None:
        if self.has_published_port_list:
            servers = self.port_list.servers.mask
            for service_id in range(0, servers.size):
                if servers[service_id]:
                    self.has_servers = True
                    logging.debug(f"Node {self.node_id} has a server with Service-ID {service_id}")
                    self.server_ServiceIDs.append(service_id)
        else:
            self.has_servers = False

    def _register_unique_id(self) -> None:
        if self.has_responded_to_getInfo:
            self.unique_id = self.info_response.unique_id

    def _register_ids(self) -> None:
        self.publisher_SubjectIDs.clear()
        self.subscriber_SubjectIDs.clear()
        self.client_ServiceIDs.clear()
        self.server_ServiceIDs.clear()
        self._register_publisher_ids()
        self._register_subscriber_ids()
        self._register_client_ids()
        self._register_server_ids()
        self.has_registered_ports = True
        logging.debug(f"Node {self.node_id} has registered all Subject/Service IDs.")
