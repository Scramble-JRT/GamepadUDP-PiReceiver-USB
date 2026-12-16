// Build against the original, unmodified headers extracted into a temp directory.
#include <iomanip>
#include <iostream>
#include <sstream>
#include <string>
#include <vector>

#ifdef MEGA_ORACLE
#include "GamepadUartFrame.h"
#else
#define GAMEPAD_UART_CONSTEXPR_TEST
#include "UartForwarder.h"
#include "PeerAck.h"
#endif

static std::vector<uint8_t> unhex(const std::string& text) {
  std::vector<uint8_t> bytes;
  for (size_t i = 0; i + 1 < text.size(); i += 2)
    bytes.push_back(static_cast<uint8_t>(std::stoul(text.substr(i, 2), nullptr, 16)));
  return bytes;
}

#ifndef MEGA_ORACLE
static std::string hex(const uint8_t* bytes, size_t size) {
  std::ostringstream out;
  for (size_t i = 0; i < size; ++i)
    out << std::hex << std::setfill('0') << std::setw(2) << unsigned(bytes[i]);
  return out.str();
}

static void printWire(const GamepadUart::Frame& frame) {
  uint8_t wire[GamepadUart::WIRE_SIZE];
  const size_t written = GamepadUart::encodeWire(wire, sizeof(wire), frame);
  std::cout << hex(wire, written) << '\n';
}
#endif

int main() {
#ifdef MEGA_ORACLE
  GamepadUart::StreamDecoder decoder;
  GamepadUart::ReceiverState mega;
#else
  ReceiverState receiver;
#endif
  char op;
  uint32_t now;
  std::string data;
  while (std::cin >> op >> now) {
#ifdef MEGA_ORACLE
    if (op != 'D' && op != 'T') return 2;
    unsigned accepted = 0;
    if (op == 'D') {
      std::cin >> data;
      for (uint8_t byte : unhex(data)) {
        GamepadUart::Frame frame;
        if (decoder.push(byte, frame)) {
          mega.accept(frame, now);
          ++accepted;
        }
      }
    }
    mega.tick(now);
    const auto& frame = mega.frame();
    std::cout << accepted << ' ' << mega.transportAlive(now) << ' ' << mega.connected(now)
              << ' ' << mega.controlsUsable(now) << ' ' << mega.userUsable(now)
              << ' ' << mega.udpAge(now) << ' ' << frame.buttons
              << ' ' << unsigned(frame.lx) << '\n';
#else
    if (op == 'L') {
      bool up;
      std::cin >> up;
      receiver.setLink(up, now);
      std::cout << "OK\n";
    } else if (op == 'V' || op == 'P') {
      std::cin >> data;
      const auto bytes = unhex(data);
      GamepadPacket packet;
      const bool valid = GamepadPacket::parse(reinterpret_cast<const char*>(bytes.data()),
                                              bytes.size(), packet);
      const bool accepted = valid && (op == 'V' || receiver.accept(packet, now));
      if (accepted && op == 'P' && !packet.input) {
        uint8_t reply[PeerAck::WIRE_SIZE];
        PeerAck::encode(reply, sizeof(reply), packet.seq, packet.ms);
        std::cout << hex(reply, sizeof(reply)) << '\n';
      } else {
        std::cout << accepted << '\n';
      }
    } else if (op == 'F') {
      receiver.tick(now);
      printWire(makeUartFrame(receiver, now));
    } else if (op == 'C') {
      std::cin >> data;
      const auto bytes = unhex(data);
      std::cout << GamepadUart::crc16(bytes.data(), bytes.size()) << '\n';
    } else if (op == 'E') {
      GamepadUart::Frame frame;
      unsigned flags, lx, ly, rx, ry, lt, rt;
      std::cin >> flags >> frame.buttons >> lx >> ly >> rx >> ry >> lt >> rt >> data;
      frame.udpAgeMs = now;
      frame.connected = flags & 1;
      frame.controlsValid = flags & 2;
      frame.userValid = flags & 4;
      frame.lx = lx; frame.ly = ly; frame.rx = rx; frame.ry = ry;
      frame.lt = lt; frame.rt = rt;
      const auto bytes = unhex(data);
      if (bytes.size() != sizeof(frame.user)) return 2;
      for (size_t i = 0; i < bytes.size(); ++i) frame.user[i] = bytes[i];
      printWire(frame);
    } else {
      return 2;
    }
#endif
  }
}
