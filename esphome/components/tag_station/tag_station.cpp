#include "tag_station.h"

#include "esphome/core/alloc_helpers.h"
#include "esphome/core/helpers.h"
#include "esphome/core/log.h"

namespace esphome::tag_station {

static const char *const TAG = "tag_station";

void TagStation::dump_config() { ESP_LOGCONFIG(TAG, "Tag station"); }

void TagStation::on_type5_memory(const char *uid, const std::vector<uint8_t> &memory) {
  this->uid_ = uid;
  this->memory_ = memory;
  this->write_pending_ = false;
  ESP_LOGD(TAG, "Tag %s: %zu bytes", uid, memory.size());
}

// The reader also reports a removal before it announces a different ISO 15693 tag
void TagStation::on_tag_removed(const char *uid) {
  if (this->uid_ != uid)
    return;  // an ISO 14443A tag, or an ISO 15693 tag whose memory was never read
  this->uid_.clear();
  this->memory_.clear();
  this->write_pending_ = false;
}

void TagStation::read(JsonObject root) const {
  root["uid"] = this->uid_;
  root["memory"] = format_hex(this->memory_.data(), this->memory_.size());
  root["write_pending"] = this->write_pending_;
}

void TagStation::write(const std::string &uid, int32_t offset, const std::string &data_hex) {
  const char *error = this->start_write_(uid, offset, data_hex);
  if (error == nullptr) {
    this->write_pending_ = true;
    this->write_error_.clear();
    return;
  }
  ESP_LOGW(TAG, "Write refused: %s", error);
  this->write_error_ = error;
}

const char *TagStation::start_write_(const std::string &uid, int32_t offset, const std::string &data_hex) {
  if (this->uid_.empty() || uid != this->uid_)
    return "that tag isn't on the reader";
  if (this->write_pending_)
    return "the last write hasn't been read back";
  const size_t len = data_hex.size() / 2;
  if (len == 0 || data_hex.size() % 2 != 0)
    return "the data isn't hex bytes";
  if (offset < 0 || size_t(offset) + len > this->memory_.size())
    return "the write goes past the memory the reader holds";
  std::vector<uint8_t> data(len);
  if (!parse_hex(data_hex, data.data(), len))
    return "the data isn't hex bytes";
  // The reader's other refusals are checked above, so this one is a poll in progress, or a
  // reader that can't load its RF configuration, which its log names
  if (!this->reader_->write(uid.c_str(), size_t(offset), data.data(), data.size()))
    return "the reader is busy, try again";
  return nullptr;
}

}  // namespace esphome::tag_station
