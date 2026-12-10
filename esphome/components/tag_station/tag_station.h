#pragma once

#include <string>
#include <vector>

#include "esphome/components/json/json_util.h"
#include "esphome/components/pn5180/pn5180.h"
#include "esphome/core/component.h"

namespace esphome::tag_station {

// Keeps the memory of the ISO 15693 tag on the reader, and reads and writes it for the API actions
class TagStation : public Component, public pn5180::TagListener {
 public:
  void dump_config() override;

  void set_reader(pn5180::PN5180 *reader) {
    this->reader_ = reader;
    reader->add_listener(this);
  }

  // Fills the read_tag response: uid, memory as hex, and write_pending. The uid is empty with no
  // tag, and until the reader has read a new tag's memory.
  void read(JsonObject root) const;
  // Writes `data_hex` at byte `offset` of the memory of the tag with UID `uid`. The outcome is in
  // write_error(). The memory that read() returns is the old one until write_pending clears.
  void write(const std::string &uid, int32_t offset, const std::string &data_hex);
  // Why the last write() was refused, empty if it was accepted
  const std::string &write_error() const { return this->write_error_; }

  void on_type5_memory(const char *uid, const std::vector<uint8_t> &memory) override;
  void on_tag_removed(const char *uid) override;

 protected:
  const char *start_write_(const std::string &uid, int32_t offset, const std::string &data_hex);

  pn5180::PN5180 *reader_{nullptr};
  std::string uid_;              // of the tag whose memory is held, empty without one
  std::vector<uint8_t> memory_;  // as the reader last read it
  bool write_pending_{false};    // a write was accepted and the reader hasn't read the tag again
  std::string write_error_;
};

}  // namespace esphome::tag_station
