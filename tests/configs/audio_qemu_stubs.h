#pragma once

#include <driver/i2s_std.h>
#include <esp_err.h>
#include <freertos/FreeRTOS.h>
#include <freertos/task.h>

#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>

// Minimal ESP-IDF 5 standard I2S driver mock for QEMU audio integration tests.
// Captures DMA writes, checks 4-byte alignment relative to the original ESP32 TX FIFO word boundary,
// simulates 16-bit mono adjacent-sample swapping, and emits @@AUDIO*@@ telemetry lines over stdout.
//
// No RTTI, no exceptions.

namespace audio_qemu_mock {

struct FakeI2SHandle {
  int dummy;
};

struct MockState {
  FakeI2SHandle handle{};
  uint32_t dma_desc_num{5};
  uint32_t dma_frame_num{160};
  uint32_t sample_rate_hz{16000};
  uint32_t data_bit_width{16};
  uint32_t slot_mode{I2S_SLOT_MODE_MONO};
  size_t dma_buffer_bytes{320};
  size_t total_dma_buf_size{1600};

  bool (*on_sent)(i2s_chan_handle_t handle, i2s_event_data_t *event, void *user_ctx){nullptr};
  void *user_ctx{nullptr};

  uint8_t dma_buf[4096]{};
  size_t dma_offset{0};
  uint32_t desc_idx{0};
  uint32_t pcm_dumped{0};
  uint32_t align_logged{0};
  uint32_t desc_logged{0};
  bool desc_had_odd_write{false};
  bool desc_had_unaligned_off{false};

  int16_t prev_sample{0};
  int16_t prev_prev_sample{0};
  bool has_prev_sample{false};
  bool has_prev_prev_sample{false};

  uint32_t silence_gap_descs{0};
  bool in_burst{false};
  uint32_t burst_first_desc{0};
  uint32_t burst_last_desc{0};
  uint32_t burst_active_descs{0};

  // Static BSS buffers to stay well within speaker_task's 4 KB stack.
  int16_t played_buf[2048]{};
  char hex_buf[4096 * 2 + 1]{};
};

static MockState s_mock;

static inline void reset_stream_counters_() {
  s_mock.dma_offset = 0;
  s_mock.desc_idx = 0;
  s_mock.pcm_dumped = 0;
  s_mock.align_logged = 0;
  s_mock.desc_logged = 0;
  s_mock.desc_had_odd_write = false;
  s_mock.desc_had_unaligned_off = false;
  s_mock.prev_sample = 0;
  s_mock.prev_prev_sample = 0;
  s_mock.has_prev_sample = false;
  s_mock.has_prev_prev_sample = false;
  s_mock.silence_gap_descs = 0;
  s_mock.in_burst = false;
  s_mock.burst_first_desc = 0;
  s_mock.burst_last_desc = 0;
  s_mock.burst_active_descs = 0;
  std::memset(s_mock.dma_buf, 0, sizeof(s_mock.dma_buf));
}

static inline void process_completed_descriptor_() {
  const size_t nbytes = s_mock.dma_buffer_bytes;
  const bool is_16bit_mono = (s_mock.slot_mode == I2S_SLOT_MODE_MONO && s_mock.data_bit_width == 16u);
  const size_t sample_cap = (nbytes / sizeof(int16_t) <= 2048) ? (nbytes / sizeof(int16_t)) : 2048;
  int16_t *played = s_mock.played_buf;

  if (is_16bit_mono) {
    // Original ESP32 clocks out the upper 16-bit word before the lower 16-bit word in each 32-bit DMA word.
    const size_t num_words = sample_cap / 2;
    for (size_t k = 0; k < num_words; k++) {
      int16_t lo = 0;
      int16_t hi = 0;
      std::memcpy(&lo, s_mock.dma_buf + k * 4, sizeof(int16_t));
      std::memcpy(&hi, s_mock.dma_buf + k * 4 + 2, sizeof(int16_t));
      played[2 * k] = hi;
      played[2 * k + 1] = lo;
    }
    if (sample_cap % 2 != 0) {
      std::memcpy(&played[sample_cap - 1], s_mock.dma_buf + num_words * 4, sizeof(int16_t));
    }
  } else {
    std::memcpy(played, s_mock.dma_buf, sample_cap * sizeof(int16_t));
  }

  bool has_nonzero = false;
  uint32_t pair_reversals = 0;
  for (size_t i = 0; i < sample_cap; i++) {
    const int32_t s = played[i];
    if (s != 0) has_nonzero = true;
    if (s_mock.has_prev_sample && s_mock.has_prev_prev_sample) {
      const int32_t d1 = std::abs(s - static_cast<int32_t>(s_mock.prev_sample));
      const int32_t d2 = std::abs(s - static_cast<int32_t>(s_mock.prev_prev_sample));
      if (d1 > 1500 && d1 > (d2 * 3) / 2 && d2 < 8000) pair_reversals++;
    }
    s_mock.prev_prev_sample = s_mock.prev_sample;
    s_mock.prev_sample = static_cast<int16_t>(s);
    s_mock.has_prev_prev_sample = s_mock.has_prev_sample;
    s_mock.has_prev_sample = true;
  }

  if (has_nonzero) {
    if (!s_mock.in_burst || s_mock.silence_gap_descs >= 15) {
      s_mock.pcm_dumped = 0;
      s_mock.desc_logged = 0;
      s_mock.burst_active_descs = 0;
      s_mock.burst_first_desc = s_mock.desc_idx;
      s_mock.in_burst = true;
    }
    s_mock.silence_gap_descs = 0;
    s_mock.burst_last_desc = s_mock.desc_idx;
    s_mock.burst_active_descs++;

    if (s_mock.desc_had_odd_write || s_mock.desc_had_unaligned_off || pair_reversals > 0 || s_mock.desc_logged < 40) {
      s_mock.desc_logged++;
      std::printf("@@AUDIODESC:idx=%u,rev=%u,odd_w=%u,unaligned_w=%u@@\n", static_cast<unsigned>(s_mock.desc_idx),
                  static_cast<unsigned>(pair_reversals), static_cast<unsigned>(s_mock.desc_had_odd_write ? 1 : 0),
                  static_cast<unsigned>(s_mock.desc_had_unaligned_off ? 1 : 0));
      std::fflush(stdout);
    }

    if (s_mock.pcm_dumped < 30u) {
      // Write via std::fputs to bypass ESPHome's fixed-size __wrap_printf buffer.
      static const char kHex[] = "0123456789ABCDEF";
      const size_t dump_bytes = sample_cap * sizeof(int16_t);
      const uint8_t *raw = reinterpret_cast<const uint8_t *>(played);
      int prefix_len = std::snprintf(s_mock.hex_buf, sizeof(s_mock.hex_buf), "@@AUDIOPCM:idx=%u,hex=",
                                     static_cast<unsigned>(s_mock.desc_idx));
      if (prefix_len > 0 && static_cast<size_t>(prefix_len) + dump_bytes * 2 + 4 < sizeof(s_mock.hex_buf)) {
        char *out = s_mock.hex_buf + prefix_len;
        for (size_t i = 0; i < dump_bytes; i++) {
          *out++ = kHex[(raw[i] >> 4) & 0x0F];
          *out++ = kHex[raw[i] & 0x0F];
        }
        *out++ = '@';
        *out++ = '@';
        *out++ = '\n';
        *out = '\0';
        std::fputs(s_mock.hex_buf, stdout);
        std::fflush(stdout);
      }
      s_mock.pcm_dumped++;
    }
  } else {
    s_mock.silence_gap_descs++;
    if (s_mock.in_burst && s_mock.silence_gap_descs == 15) {
      std::printf("@@AUDIOEND:active=%u,first=%u,last=%u@@\n", static_cast<unsigned>(s_mock.burst_active_descs),
                  static_cast<unsigned>(s_mock.burst_first_desc), static_cast<unsigned>(s_mock.burst_last_desc));
      std::fflush(stdout);
      s_mock.in_burst = false;
    }
  }

  s_mock.desc_had_odd_write = false;
  s_mock.desc_had_unaligned_off = false;
  s_mock.dma_offset = 0;
  s_mock.desc_idx++;

  // Pace at ~10 ms per DMA descriptor and invoke on_sent so I2SAudioSpeaker's lockstep queues stay synced.
  vTaskDelay(pdMS_TO_TICKS(10));
  if (s_mock.on_sent != nullptr) {
    i2s_event_data_t evt{};
    evt.dma_buf = s_mock.dma_buf;
    evt.size = nbytes;
    s_mock.on_sent(reinterpret_cast<i2s_chan_handle_t>(&s_mock.handle), &evt, s_mock.user_ctx);
  }
}

}  // namespace audio_qemu_mock

extern "C" {

esp_err_t __wrap_i2s_new_channel(const i2s_chan_config_t *chan_cfg, i2s_chan_handle_t *ret_tx_handle,
                                 i2s_chan_handle_t *ret_rx_handle) {
  if (chan_cfg == nullptr || ret_tx_handle == nullptr) return ESP_ERR_INVALID_ARG;
  audio_qemu_mock::s_mock.dma_desc_num = chan_cfg->dma_desc_num;
  audio_qemu_mock::s_mock.dma_frame_num = chan_cfg->dma_frame_num;
  *ret_tx_handle = reinterpret_cast<i2s_chan_handle_t>(&audio_qemu_mock::s_mock.handle);
  if (ret_rx_handle != nullptr) *ret_rx_handle = nullptr;
  return ESP_OK;
}

esp_err_t __wrap_i2s_channel_init_std_mode(i2s_chan_handle_t handle, const i2s_std_config_t *std_cfg) {
  if (std_cfg == nullptr) return ESP_ERR_INVALID_ARG;
  auto &m = audio_qemu_mock::s_mock;
  m.sample_rate_hz = std_cfg->clk_cfg.sample_rate_hz;
  m.data_bit_width = static_cast<uint32_t>(std_cfg->slot_cfg.data_bit_width);
  m.slot_mode = static_cast<uint32_t>(std_cfg->slot_cfg.slot_mode);

  const uint32_t channels = (m.slot_mode == I2S_SLOT_MODE_STEREO) ? 2u : 1u;
  m.dma_buffer_bytes = static_cast<size_t>(m.dma_frame_num) * channels * (m.data_bit_width / 8u);
  if (m.dma_buffer_bytes == 0) m.dma_buffer_bytes = 320;
  if (m.dma_buffer_bytes > sizeof(m.dma_buf)) m.dma_buffer_bytes = sizeof(m.dma_buf);
  m.total_dma_buf_size = static_cast<size_t>(m.dma_desc_num) * m.dma_buffer_bytes;

  audio_qemu_mock::reset_stream_counters_();
  std::printf("@@AUDIOCFG:rate=%u,bits=%u,mode=%u,frames=%u@@\n", static_cast<unsigned>(m.sample_rate_hz),
              static_cast<unsigned>(m.data_bit_width), static_cast<unsigned>(m.slot_mode),
              static_cast<unsigned>(m.dma_frame_num));
  std::fflush(stdout);
  return ESP_OK;
}

esp_err_t __wrap_i2s_channel_get_info(i2s_chan_handle_t handle, i2s_chan_info_t *chan_info) {
  if (chan_info == nullptr) return ESP_ERR_INVALID_ARG;
  std::memset(chan_info, 0, sizeof(*chan_info));
  chan_info->total_dma_buf_size = audio_qemu_mock::s_mock.total_dma_buf_size;
  return ESP_OK;
}

esp_err_t __wrap_i2s_channel_preload_data(i2s_chan_handle_t handle, const void *src, size_t size,
                                          size_t *bytes_loaded) {
  if (bytes_loaded != nullptr) *bytes_loaded = size;
  return ESP_OK;
}

esp_err_t __wrap_i2s_channel_register_event_callback(i2s_chan_handle_t handle, const i2s_event_callbacks_t *callbacks,
                                                     void *user_ctx) {
  audio_qemu_mock::s_mock.on_sent = (callbacks != nullptr) ? callbacks->on_sent : nullptr;
  audio_qemu_mock::s_mock.user_ctx = user_ctx;
  return ESP_OK;
}

esp_err_t __wrap_i2s_channel_enable(i2s_chan_handle_t handle) { return ESP_OK; }

esp_err_t __wrap_i2s_channel_write(i2s_chan_handle_t handle, const void *src, size_t size, size_t *bytes_written,
                                   uint32_t timeout_ms) {
  auto &m = audio_qemu_mock::s_mock;
  if (bytes_written != nullptr) *bytes_written = size;
  if (src == nullptr || size == 0) return ESP_OK;

  const bool odd_samples = (size % 4u) != 0u;
  const bool unaligned_off = (m.dma_offset % 4u) != 0u;
  if (odd_samples || unaligned_off) {
    if (odd_samples) m.desc_had_odd_write = true;
    if (unaligned_off) m.desc_had_unaligned_off = true;
    if (m.align_logged < 80) {
      m.align_logged++;
      std::printf("@@AUDIOALIGN:desc=%u,off=%u,size=%u@@\n", static_cast<unsigned>(m.desc_idx),
                  static_cast<unsigned>(m.dma_offset), static_cast<unsigned>(size));
      std::fflush(stdout);
    }
  }

  const uint8_t *ptr = static_cast<const uint8_t *>(src);
  size_t remaining = size;
  while (remaining > 0) {
    const size_t space = m.dma_buffer_bytes - m.dma_offset;
    const size_t copy_len = (remaining < space) ? remaining : space;
    std::memcpy(m.dma_buf + m.dma_offset, ptr, copy_len);
    m.dma_offset += copy_len;
    ptr += copy_len;
    remaining -= copy_len;
    if (m.dma_offset == m.dma_buffer_bytes) audio_qemu_mock::process_completed_descriptor_();
  }
  return ESP_OK;
}

esp_err_t __wrap_i2s_channel_disable(i2s_chan_handle_t handle) { return ESP_OK; }

esp_err_t __wrap_i2s_del_channel(i2s_chan_handle_t handle) {
  audio_qemu_mock::s_mock.on_sent = nullptr;
  audio_qemu_mock::s_mock.user_ctx = nullptr;
  return ESP_OK;
}

}  // extern "C"
