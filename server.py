import argparse
import random
import socket
import struct
import threading
import time
from dataclasses import dataclass
from typing import List, Optional, Tuple

MAGIC_COOKIE = 0xABCDDCBA

MSG_OFFER = 0x2
MSG_REQUEST = 0x3
MSG_PAYLOAD = 0x4

# תוצאת סיבוב (server -> client)
RESULT_NOT_OVER = 0x0
RESULT_TIE = 0x1
RESULT_LOSS = 0x2
RESULT_WIN = 0x3

UDP_CLIENT_LISTEN_PORT = 13122
OFFER_INTERVAL_SEC = 1.0

# Suit encoding 0-3: H D C S
SUIT_SYMBOL = {0: "♥", 1: "♦", 2: "♣", 3: "♠"}


@dataclass(frozen=True)
class Card:
    rank: int  # 1-13
    suit: int  # 0-3

    def value(self) -> int:
        if self.rank == 1:
            return 11
        if 11 <= self.rank <= 13:
            return 10
        return self.rank

    def pretty(self) -> str:
        rank_map = {1: "A", 11: "J", 12: "Q", 13: "K"}
        r = rank_map.get(self.rank, str(self.rank))
        return f"{r}{SUIT_SYMBOL.get(self.suit, '?')}"


class Deck:
    def __init__(self) -> None:
        self.cards: List[Card] = [Card(rank=r, suit=s) for s in range(4) for r in range(1, 14)]
        random.shuffle(self.cards)

    def draw(self) -> Card:
        return self.cards.pop()


def hand_total(hand: List[Card]) -> int:
    return sum(c.value() for c in hand)


def pad_name(name: str, length: int = 32) -> bytes:
    raw = name.encode("utf-8", errors="replace")[:length]
    return raw + b"\x00" * (length - len(raw))


def unpack_name(raw: bytes) -> str:
    return raw.split(b"\x00", 1)[0].decode("utf-8", errors="replace")


def recv_exact(sock: socket.socket, n: int) -> Optional[bytes]:
    """Receive exactly n bytes; return None if peer closed connection."""
    data = b""
    while len(data) < n:
        chunk = sock.recv(n - len(data))
        if not chunk:
            return None
        data += chunk
    return data


def log(prefix: str, msg: str) -> None:
    print(f"{prefix} {msg}", flush=True)


def pack_offer(tcp_port: int, server_name: str) -> bytes:
    # cookie(4) type(1) port(2) name(32)
    return struct.pack("!IBH32s", MAGIC_COOKIE, MSG_OFFER, tcp_port, pad_name(server_name))


def pack_server_payload(result: int, card: Optional[Card]) -> bytes:
    # cookie(4) type(1) result(1) rank(2) suit(1)  => total 9 bytes
    if card is None:
        rank, suit = 0, 0
    else:
        rank, suit = int(card.rank), int(card.suit)
    return struct.pack("!IBBHB", MAGIC_COOKIE, MSG_PAYLOAD, result, rank, suit)


def unpack_client_payload(data: bytes) -> Optional[str]:
    """
    Client payload:
      cookie(4) type(1) decision(5 bytes): "Hittt" or "Stand"
    total 10 bytes
    """
    if len(data) != 10:
        return None
    cookie, mtype = struct.unpack("!IB", data[:5])
    if cookie != MAGIC_COOKIE or mtype != MSG_PAYLOAD:
        return None
    decision = data[5:10].decode("utf-8", errors="replace")
    if decision not in ("Hittt", "Stand"):
        return None
    return decision


class BlackjackServer:
    def __init__(self, server_name: str, tcp_port: int) -> None:
        self.server_name = server_name

        # TCP listen socket (blocking)
        self.tcp_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.tcp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.tcp_sock.bind(("", tcp_port))
        self.tcp_sock.listen()
        self.tcp_port = self.tcp_sock.getsockname()[1]

        # UDP broadcast socket
        self.udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.udp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        self.udp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)

    def start(self) -> None:
        ip = self._local_ip_guess()
        log("[SERVER]", f"Server started, listening on IP address {ip}")
        log("[SERVER]", f"TCP port: {self.tcp_port}")
        log("[UDP]", "Sending offer announcements...")

        threading.Thread(target=self._offer_loop, daemon=True).start()
        self._accept_loop()

    def _local_ip_guess(self) -> str:
        try:
            tmp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            tmp.connect(("8.8.8.8", 80))
            ip = tmp.getsockname()[0]
            tmp.close()
            return ip
        except Exception:
            return "0.0.0.0"

    def _offer_loop(self) -> None:
        offer = pack_offer(self.tcp_port, self.server_name)
        while True:
            try:
                self.udp_sock.sendto(offer, ("<broadcast>", UDP_CLIENT_LISTEN_PORT))
            except Exception as e:
                log("[UDP][ERROR]", f"Failed to send offer: {e}")
            time.sleep(OFFER_INTERVAL_SEC)

    def _accept_loop(self) -> None:
        while True:
            try:
                client_sock, addr = self.tcp_sock.accept()  # blocking
            except Exception as e:
                log("[TCP][ERROR]", f"Accept error: {e}")
                continue

            log("[TCP]", f"New client connected from {addr[0]}:{addr[1]}")
            threading.Thread(target=self._handle_client, args=(client_sock, addr), daemon=True).start()

    def _handle_client(self, client_sock: socket.socket, addr: Tuple[str, int]) -> None:
        try:
            # Request: cookie(4) type(1) rounds(1) name(32) => 38 bytes
            req = recv_exact(client_sock, 38)
            if req is None:
                log("[TCP]", f"Client {addr[0]} disconnected before sending request.")
                return

            cookie, mtype, rounds = struct.unpack("!IBB", req[:6])
            if cookie != MAGIC_COOKIE or mtype != MSG_REQUEST:
                log("[TCP][ERROR]", "Invalid request (cookie/type). Disconnecting.")
                return

            team_name = unpack_name(req[6:38])
            if not (1 <= rounds <= 255):
                log("[TCP][ERROR]", f'Invalid rounds={rounds} from "{team_name}". Disconnecting.')
                return

            log("[TCP]", f'Received request from team "{team_name}" - rounds: {rounds}')

            for r in range(1, rounds + 1):
                ok = self._play_round(client_sock, team_name, r)
                if not ok:
                    log("[TCP]", f'Client "{team_name}" disconnected mid-session.')
                    return

            log("[TCP]", f'Client "{team_name}" finished session. Closing connection.')

        except Exception as e:
            log("[TCP][ERROR]", f"Client handler error: {e}")
        finally:
            try:
                client_sock.close()
            except Exception:
                pass

    def _send_payload(self, sock: socket.socket, result: int, card: Optional[Card]) -> bool:
        try:
            sock.sendall(pack_server_payload(result, card))
            return True
        except Exception as e:
            log("[TCP][ERROR]", f"Send failed: {e}")
            return False

    def _recv_decision(self, sock: socket.socket) -> Optional[str]:
        data = recv_exact(sock, 10)
        if data is None:
            return None
        return unpack_client_payload(data)

    def _play_round(self, sock: socket.socket, team_name: str, round_num: int) -> bool:
        deck = Deck()
        player: List[Card] = []
        dealer: List[Card] = []

        # Initial deal
        player.append(deck.draw())
        player.append(deck.draw())
        dealer_up = deck.draw()
        dealer_hidden = deck.draw()
        dealer.append(dealer_up)
        dealer.append(dealer_hidden)

        log("[GAME]", f"--- Round {round_num} vs {team_name} ---")
        log("[GAME]", f"Player cards: {player[0].pretty()}, {player[1].pretty()} (total {hand_total(player)})")
        log("[GAME]", f"Dealer shows: {dealer_up.pretty()}")

        # Send initial 3 cards: P1, P2, DealerUp
        if not self._send_payload(sock, RESULT_NOT_OVER, player[0]): return False
        if not self._send_payload(sock, RESULT_NOT_OVER, player[1]): return False
        if not self._send_payload(sock, RESULT_NOT_OVER, dealer_up): return False

        # Player turn
        while True:
            p_total = hand_total(player)
            if p_total > 21:
                log("[GAME]", "Player busts. Dealer wins.")
                self._send_payload(sock, RESULT_LOSS, None)
                return True

            decision = self._recv_decision(sock)
            if decision is None:
                return False

            log("[GAME]", f"Player decision: {decision}")

            if decision == "Stand":
                break

            # Hit
            new_card = deck.draw()
            player.append(new_card)
            p_total = hand_total(player)
            log("[GAME]", f"Dealt to player: {new_card.pretty()} (total {p_total})")

            if not self._send_payload(sock, RESULT_NOT_OVER, new_card):
                return False

            if p_total > 21:
                log("[GAME]", "Player busts. Dealer wins.")
                self._send_payload(sock, RESULT_LOSS, None)
                return True

        # Dealer turn (player didn't bust)
        log("[GAME]", f"Dealer reveals hidden card: {dealer_hidden.pretty()} (total {hand_total(dealer)})")
        if not self._send_payload(sock, RESULT_NOT_OVER, dealer_hidden):
            return False

        # Dealer hits while total < 17
        while hand_total(dealer) < 17:
            new_card = deck.draw()
            dealer.append(new_card)
            d_total = hand_total(dealer)
            log("[GAME]", f"Dealer hits: {new_card.pretty()} (total {d_total})")

            if not self._send_payload(sock, RESULT_NOT_OVER, new_card):
                return False

            if d_total > 21:
                log("[GAME]", "Dealer busts. Player wins.")
                self._send_payload(sock, RESULT_WIN, None)
                return True

        log("[GAME]", f"Dealer stands (total {hand_total(dealer)})")

        # Decide winner
        p_total = hand_total(player)
        d_total = hand_total(dealer)

        if p_total > d_total:
            log("[GAME]", f"Result: Player WIN (player {p_total} vs dealer {d_total})")
            self._send_payload(sock, RESULT_WIN, None)
        elif d_total > p_total:
            log("[GAME]", f"Result: Player LOSS (player {p_total} vs dealer {d_total})")
            self._send_payload(sock, RESULT_LOSS, None)
        else:
            log("[GAME]", f"Result: TIE (player {p_total} vs dealer {d_total})")
            self._send_payload(sock, RESULT_TIE, None)

        return True


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--name", default="Team Server", help="Server team name (<=32 bytes UTF-8)")
    parser.add_argument("--tcp-port", type=int, default=0, help="TCP port (0 = auto)")
    args = parser.parse_args()

    BlackjackServer(args.name, args.tcp_port).start()


if __name__ == "__main__":
    main()