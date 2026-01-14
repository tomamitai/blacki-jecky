import argparse
import socket
import struct
import sys
from dataclasses import dataclass
from typing import List, Optional, Tuple

MAGIC_COOKIE = 0xABCDDCBA

MSG_OFFER = 0x2
MSG_REQUEST = 0x3
MSG_PAYLOAD = 0x4

RESULT_NOT_OVER = 0x0
RESULT_TIE = 0x1
RESULT_LOSS = 0x2
RESULT_WIN = 0x3

UDP_LISTEN_PORT = 13122

SUIT_SYMBOL = {0: "♥", 1: "♦", 2: "♣", 3: "♠"}


@dataclass(frozen=True)
class Card:
    rank: int
    suit: int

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


def pad_name(name: str, length: int = 32) -> bytes:
    raw = name.encode("utf-8", errors="replace")[:length]
    return raw + b"\x00" * (length - len(raw))


def unpack_name(raw: bytes) -> str:
    return raw.split(b"\x00", 1)[0].decode("utf-8", errors="replace")


def recv_exact(sock: socket.socket, n: int) -> Optional[bytes]:
    data = b""
    while len(data) < n:
        chunk = sock.recv(n - len(data))
        if not chunk:
            return None
        data += chunk
    return data


def pack_request(rounds: int, client_name: str) -> bytes:
    # cookie(4) type(1) rounds(1) name(32) => 38 bytes
    return struct.pack("!IBB32s", MAGIC_COOKIE, MSG_REQUEST, rounds, pad_name(client_name))


def pack_client_payload(decision: str) -> bytes:
    # cookie(4) type(1) decision(5)
    if decision not in ("Hittt", "Stand"):
        raise ValueError("Decision must be Hittt or Stand")
    return struct.pack("!IB5s", MAGIC_COOKIE, MSG_PAYLOAD, decision.encode("utf-8"))


def unpack_offer(data: bytes) -> Optional[Tuple[int, str]]:
    # cookie(4) type(1) tcp_port(2) name(32) => 39 bytes
    if len(data) != 39:
        return None
    cookie, mtype, tcp_port = struct.unpack("!IBH", data[:7])
    if cookie != MAGIC_COOKIE or mtype != MSG_OFFER:
        return None
    name = unpack_name(data[7:39])
    return tcp_port, name


def unpack_server_payload(data: bytes) -> Optional[Tuple[int, Optional[Card]]]:
    # cookie(4) type(1) result(1) rank(2) suit(1) => 9 bytes
    if len(data) != 9:
        return None
    cookie, mtype, result, rank, suit = struct.unpack("!IBBHB", data)
    if cookie != MAGIC_COOKIE or mtype != MSG_PAYLOAD:
        return None

    card = None
    if 1 <= rank <= 13 and 0 <= suit <= 3:
        card = Card(rank=rank, suit=suit)
    return result, card


def read_payload(sock: socket.socket) -> Optional[Tuple[int, Optional[Card]]]:
    raw = recv_exact(sock, 9)
    if raw is None:
        return None
    return unpack_server_payload(raw)


def hand_total(hand: List[Card]) -> int:
    return sum(c.value() for c in hand)


def ask_rounds() -> int:
    while True:
        s = input("How many rounds do you want to play? (1-255): ").strip()
        try:
            n = int(s)
            if 1 <= n <= 255:
                return n
        except ValueError:
            pass
        print("Please enter a number between 1 and 255.")


def ask_decision() -> str:
    while True:
        s = input("Hit or stand? [h/s]: ").strip().lower()
        if s in ("h", "hit"):
            return "Hittt"
        if s in ("s", "stand"):
            return "Stand"
        print("Please type 'h' for hit or 's' for stand.")


def print_cards(prefix: str, cards: List[Card]) -> None:
    pretty = ", ".join(c.pretty() for c in cards) if cards else "(none)"
    print(f"{prefix}{pretty}")


def run_client(team_name: str) -> None:
    # UDP listen for offers (blocking)
    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        udp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    except Exception:
        pass
    udp.bind(("", UDP_LISTEN_PORT))

    print("Client started, listening for offer requests...")

    while True:
        try:
            data, (server_ip, _) = udp.recvfrom(2048)
        except KeyboardInterrupt:
            print("\nExiting.")
            return
        except Exception as e:
            print(f"[UDP][ERROR] recv error: {e}")
            continue

        offer = unpack_offer(data)
        if offer is None:
            continue

        tcp_port, server_name = offer
        print(f'Received offer from {server_ip} (server name: "{server_name}", tcp port: {tcp_port})')

        # TCP connect (blocking)
        tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            tcp.connect((server_ip, tcp_port))
        except Exception as e:
            print(f"[TCP][ERROR] Could not connect: {e}")
            tcp.close()
            continue

        rounds = ask_rounds()

        # Send request
        try:
            tcp.sendall(pack_request(rounds, team_name))
        except Exception as e:
            print(f"[TCP][ERROR] Failed to send request: {e}")
            tcp.close()
            continue

        wins = losses = ties = 0
        played = 0

        try:
            for r in range(1, rounds + 1):
                print(f"\n=== Round {r}/{rounds} ===")
                played += 1

                player_cards: List[Card] = []
                dealer_cards: List[Card] = []

                # Receive initial 3 cards: player, player, dealer upcard
                for i in range(3):
                    payload = read_payload(tcp)
                    if payload is None:
                        raise ConnectionError("Disconnected during initial deal")
                    result, card = payload
                    if card is None:
                        raise ValueError("Invalid/missing card in initial deal")

                    if i < 2:
                        player_cards.append(card)
                    else:
                        dealer_cards.append(card)

                print_cards("Your cards: ", player_cards)
                print(f"Your total: {hand_total(player_cards)}")
                print_cards("Dealer shows: ", dealer_cards)
                print("Dealer second card: (hidden)")

                # Player turn
                round_over = False
                while True:
                    decision = ask_decision()
                    tcp.sendall(pack_client_payload(decision))

                    if decision == "Stand":
                        break

                    payload = read_payload(tcp)
                    if payload is None:
                        raise ConnectionError("Disconnected after hit")
                    result, card = payload

                    if card is not None:
                        player_cards.append(card)
                        print(f"You drew: {card.pretty()} (total {hand_total(player_cards)})")

                    if result != RESULT_NOT_OVER:
                        round_over = True
                        if result == RESULT_WIN:
                            wins += 1
                            print("Result: WIN")
                        elif result == RESULT_LOSS:
                            losses += 1
                            print("Result: LOSS")
                        else:
                            ties += 1
                            print("Result: TIE")
                        break

                    if hand_total(player_cards) > 21:
                        payload2 = read_payload(tcp)
                        if payload2 is None:
                            raise ConnectionError("Disconnected after bust result")
                        result2, _ = payload2
                        round_over = True
                        if result2 == RESULT_LOSS:
                            losses += 1
                            print("You busted!")
                            print("Result: LOSS")
                        elif result2 == RESULT_WIN:
                            wins += 1
                            print("Result: WIN")
                        elif result2 == RESULT_TIE:
                            ties += 1
                            print("Result: TIE")
                        else:
                            print("Round ended.")
                        break

                if round_over:
                    continue

                # Dealer turn:
                payload = read_payload(tcp)
                if payload is None:
                    raise ConnectionError("Disconnected during dealer reveal")
                result, card = payload
                if card is not None:
                    dealer_cards.append(card)
                    print(f"Dealer reveals: {card.pretty()} (dealer total {hand_total(dealer_cards)})")

                while True:
                    payload = read_payload(tcp)
                    if payload is None:
                        raise ConnectionError("Disconnected during dealer actions")
                    result, card = payload

                    if card is not None:
                        dealer_cards.append(card)
                        print(f"Dealer draws: {card.pretty()} (dealer total {hand_total(dealer_cards)})")

                    if result != RESULT_NOT_OVER:
                        if result == RESULT_WIN:
                            wins += 1
                            print("Result: WIN")
                        elif result == RESULT_LOSS:
                            losses += 1
                            print("Result: LOSS")
                        else:
                            ties += 1
                            print("Result: TIE")
                        break

        except Exception as e:
            print(f"[TCP][ERROR] {e}")
        finally:
            try:
                tcp.close()
            except Exception:
                pass

        win_rate = (wins / played) if played > 0 else 0.0
        print(f"\nFinished playing {played} rounds, win rate: {win_rate:.2%}")
        print("Returning to listen for offers...\n")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--name", default="Team Client", help="Client team name (<=32 bytes UTF-8)")
    args = parser.parse_args()

    try:
        run_client(args.name)
    except KeyboardInterrupt:
        print("\nExiting.")
        sys.exit(0)


if __name__ == "__main__":
    main()