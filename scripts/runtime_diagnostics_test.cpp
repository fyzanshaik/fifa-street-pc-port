// Real SDL callback, software-only stream: no device, window or guest launch.
#include <algorithm>
#include <array>
#include <atomic>
#include <bit>
#include <chrono>
#include <cmath>
#include <cstdio>
#include <cstring>
#include <ctime>
#include <thread>
#include <vector>

#include <rex/perf/runtime_diagnostics.h>

#ifndef REX_RUNTIME_DIAG_STANDALONE
#include <rex/audio/downmix.h>
#include <rex/audio/flags.h>
#include <rex/audio/sdl/sdl_audio_driver.h>
#include <rex/cvar.h>
#endif

namespace diag = rex::perf::diagnostics;
namespace {
int failed = 0, checks = 0;
void Check(bool pass, const char* name) {
  std::printf("%s %s\n", pass ? "PASS" : "FAIL", name);
  ++checks; failed += !pass;
}
#ifndef REX_RUNTIME_DIAG_STANDALONE
class CallbackFixture : public rex::audio::sdl::SDLAudioDriver {
 public:
  CallbackFixture(rex::thread::Semaphore* semaphore, uint8_t channels)
      : SDLAudioDriver(nullptr, semaphore) {
    sdl_device_channels_ = channels;
    SDL_AudioSpec format{SDL_AUDIO_F32LE, channels, 48000};
    sdl_stream_ = SDL_CreateAudioStream(&format, &format);
    if (!sdl_stream_) { std::fprintf(stderr, "SDL: %s\n", SDL_GetError()); std::exit(2); }
    diagnostics_ = diag::RegisterAudio(channels, channels, 48000, 512);
  }
  ~CallbackFixture() override { Shutdown(); }
  diag::AudioProbe* Probe() { return diagnostics_.get(); }
  int BlockBytes() const { return 256 * sdl_device_channels_ * sizeof(float); }
  void Push(float left = 0.125f, float right = -0.25f) {
    auto* block = new float[256 * 6]{};
    for (size_t i = 0; i < 256; ++i) {
      block[i] = std::bit_cast<float>(__builtin_bswap32(std::bit_cast<uint32_t>(left)));
      block[256 + i] = std::bit_cast<float>(__builtin_bswap32(std::bit_cast<uint32_t>(right)));
    }
    std::lock_guard<std::mutex> lock(frames_mutex_);
    frames_queued_.push(block);
    if (diagnostics_) diagnostics_->Submitted(diag::NowUs(), block, 256 * 6 * sizeof(float), frames_queued_.size());
  }
  std::vector<float> Request(int bytes) {
    SDL_LockAudioStream(sdl_stream_);
    SDLCallback(this, sdl_stream_, bytes, bytes);
    SDL_UnlockAudioStream(sdl_stream_);
    const int queued = SDL_GetAudioStreamQueued(sdl_stream_);
    if (queued < 0 || queued % sizeof(float)) std::exit(2);
    if (queued == 0) return {};
    std::vector<float> output(queued / sizeof(float));
    const int read = SDL_GetAudioStreamData(sdl_stream_, output.data(), queued);
    if (read != queued) { std::fprintf(stderr, "SDL read=%d queued=%d: %s\n", read, queued, SDL_GetError()); std::exit(2); }
    return output;
  }
};
bool Silent(const std::vector<float>& pcm) {
  return std::all_of(pcm.begin(), pcm.end(), [](float v) { return v == 0; });
}
bool Take(rex::thread::Semaphore* s) {
  return rex::thread::Wait(s, false, std::chrono::milliseconds(0)) == rex::thread::WaitResult::kSuccess;
}
#endif

bool EmptyWindow(const diag::AudioProbe::WindowSnapshot& w) {
  return w.submit_gap_max_us == 0 && w.callback_gap_max_us == 0 &&
         w.callback_max_us == 0 && w.submit_gaps_gt_21ms == 0 &&
         w.submit_gaps_gt_42ms == 0 && w.callback_gaps_gt_42ms == 0;
}

void CheckSubmitThresholdBoundaries() {
  diag::AudioProbe probe;
  const unsigned char pcm[] = {1, 2, 3, 4};
  probe.Submitted(100, pcm, sizeof(pcm), 1);
  probe.Submitted(21100, pcm, sizeof(pcm), 1);   // gap 21000: not counted
  probe.Submitted(42101, pcm, sizeof(pcm), 1);   // gap 21001: >21ms only
  probe.Submitted(84101, pcm, sizeof(pcm), 1);   // gap 42000: >21ms only
  probe.Submitted(126102, pcm, sizeof(pcm), 1);  // gap 42001: both
  probe.Submitted(100, pcm, sizeof(pcm), 1);     // non-monotonic: ignored
  Check(probe.submit_gap_max_us == 42001 && probe.window_submit_gap_max_us == 42001,
        "submit gap maximum tracks exact threshold boundaries");
  Check(probe.submit_gaps_gt_21ms == 3 && probe.submit_gaps_gt_42ms == 1 &&
        probe.window_submit_gaps_gt_21ms == 3 && probe.window_submit_gaps_gt_42ms == 1,
        "submit threshold counters respect strict >21ms and >42ms boundaries");
  Check(probe.submitted == 6, "non-monotonic submit timestamp still records the block");
}

void CheckCallbackThresholdBoundaries() {
  diag::AudioProbe probe;
  probe.BeginCallback(100, 24);
  probe.BeginCallback(42100, 24);  // gap 42000: not counted
  probe.BeginCallback(84101, 24);  // gap 42001: counted
  probe.BeginCallback(50, 24);     // non-monotonic: ignored
  probe.EndCallback(100, 130);     // 30 us
  probe.EndCallback(500, 400);     // end < start: ignored
  Check(probe.callback_gap_max_us == 42001 && probe.window_callback_gap_max_us == 42001,
        "callback gap maximum tracks the strict 42ms boundary");
  Check(probe.callback_gaps_gt_42ms == 1 && probe.window_callback_gaps_gt_42ms == 1,
        "callback threshold counter ignores exactly 42ms and non-monotonic stamps");
  Check(probe.callback_max_us == 30 && probe.window_callback_max_us == 30,
        "callback duration ignores non-monotonic end timestamps");
}

void CheckWindowSnapshots() {
  diag::AudioProbe probe;
  const unsigned char pcm[] = {1, 2, 3, 4};
  // Window 1: 55 ms submit gap, 50 ms callback gap, 3 ms callback, queue 1..5.
  probe.Submitted(100, pcm, sizeof(pcm), 1);
  probe.Submitted(55100, pcm, sizeof(pcm), 5);
  probe.BeginCallback(100, 6144);
  probe.BeginCallback(50100, 6144);
  probe.EndCallback(100, 3100);
  probe.SetQueueDepth(2);
  const auto w1 = probe.TakeWindow();
  Check(w1.submit_gap_max_us == 55000 && w1.callback_gap_max_us == 50000 &&
        w1.callback_max_us == 3000 && w1.queue_min == 1 && w1.queue_max == 5 &&
        w1.submit_gaps_gt_21ms == 1 && w1.submit_gaps_gt_42ms == 1 &&
        w1.callback_gaps_gt_42ms == 1,
        "window snapshot captures spike maxima, queue bounds and threshold counts");
  // Window 2: steady 5333 us submit gap, 10667 us callback gap, 150 us callback.
  probe.Submitted(60433, pcm, sizeof(pcm), 3);
  probe.BeginCallback(60767, 6144);
  probe.EndCallback(60767, 60917);
  probe.SetQueueDepth(4);
  const auto w2 = probe.TakeWindow();
  Check(w2.submit_gap_max_us == 5333 && w2.callback_gap_max_us == 10667 &&
        w2.callback_max_us == 150 && w2.queue_min == 3 && w2.queue_max == 4 &&
        w2.submit_gaps_gt_21ms == 0 && w2.submit_gaps_gt_42ms == 0 &&
        w2.callback_gaps_gt_42ms == 0,
        "window snapshot resets to steady-state values");
  Check(probe.submit_gap_max_us == 55000 && probe.callback_gap_max_us == 50000 &&
        probe.callback_max_us == 3000 && probe.queue_max == 5 &&
        probe.submit_gaps_gt_21ms == 1 && probe.submit_gaps_gt_42ms == 1 &&
        probe.callback_gaps_gt_42ms == 1,
        "run-wide maxima and cumulative counters stay latched across windows");
  // Window 3: idle, no calls while queue_depth is 4.
  const auto w3 = probe.TakeWindow();
  Check(EmptyWindow(w3) && w3.queue_min == 4 && w3.queue_max == 4,
        "idle window reports current queue depth without no-sample sentinel");
  // Window 4: empty active window sets zero depth.
  probe.SetQueueDepth(0);
  const auto w4 = probe.TakeWindow();
  Check(EmptyWindow(w4) && w4.queue_min == 0 && w4.queue_max == 0,
        "empty active window reports zero queue bounds");
  // Fresh probe: never used.
  diag::AudioProbe fresh;
  const auto unused = fresh.TakeWindow();
  Check(EmptyWindow(unused) && unused.queue_min == 0 && unused.queue_max == 0,
        "unused probe snapshot reports all zeros");
}

void CheckConcurrentWindowConservation() {
  diag::AudioProbe probe;
  const unsigned char pcm[] = {1, 2, 3, 4};
  constexpr int kBlocks = 10000;
  std::thread producer([&] {
    uint64_t now = 1000;
    for (int i = 0; i < kBlocks; ++i) {
      if (i > 0) now += (i % 2) ? 50000 : 30000;
      probe.Submitted(now, pcm, sizeof(pcm), static_cast<uint64_t>(i % 7));
    }
  });
  std::thread callback([&] {
    uint64_t now = 1000;
    for (int i = 0; i < kBlocks; ++i) {
      if (i > 0) now += 50000;
      probe.BeginCallback(now, 6144);
      probe.EndCallback(now, now + 150);
    }
  });
  uint64_t sum_21 = 0, sum_42 = 0, sum_cb42 = 0;
  bool bounds_ok = true;
  const auto consume = [&](const diag::AudioProbe::WindowSnapshot& win) {
    bounds_ok = bounds_ok && win.queue_min <= win.queue_max;
    sum_21 += win.submit_gaps_gt_21ms;
    sum_42 += win.submit_gaps_gt_42ms;
    sum_cb42 += win.callback_gaps_gt_42ms;
  };
  while (probe.submitted.load(std::memory_order_relaxed) < kBlocks ||
         probe.callbacks.load(std::memory_order_relaxed) < kBlocks) {
    consume(probe.TakeWindow());
    std::this_thread::yield();
  }
  producer.join();
  callback.join();
  consume(probe.TakeWindow());
  const auto total_21 = probe.submit_gaps_gt_21ms.load(std::memory_order_relaxed);
  const auto total_42 = probe.submit_gaps_gt_42ms.load(std::memory_order_relaxed);
  const auto total_cb42 = probe.callback_gaps_gt_42ms.load(std::memory_order_relaxed);
  Check(bounds_ok, "concurrent window snapshots preserve queue_min <= queue_max");
  Check(sum_21 == total_21 && sum_42 == total_42 && sum_cb42 == total_cb42 &&
        total_21 == 9999 && total_42 == 5000 && total_cb42 == 9999,
        "per-window threshold counts conserve exact concurrent totals");
}

#ifdef REX_RUNTIME_DIAG_STANDALONE
int RunStandaloneBenchmark() {
  auto probe = diag::RegisterAudio(6, 6, 48000, 1024);
  std::array<uint8_t, 256 * 6 * sizeof(float)> block{};
  for (size_t i = 0; i < 256; ++i) {
    const auto left = __builtin_bswap32(std::bit_cast<uint32_t>(0.125f));
    const auto right = __builtin_bswap32(std::bit_cast<uint32_t>(-0.25f));
    std::memcpy(block.data() + i * sizeof(float), &left, sizeof(left));
    std::memcpy(block.data() + (256 + i) * sizeof(float), &right, sizeof(right));
  }
  timespec start{}, end{};
  clock_gettime(CLOCK_THREAD_CPUTIME_ID, &start);
  constexpr int blocks = 100000;
  uint64_t now = 0;
  for (int i = 0; i < blocks; ++i) {
    now += 5333;
    if (probe) {
      probe->Submitted(now, block.data(), block.size(), 1);
      probe->BeginCallback(now, static_cast<int>(block.size()));
      probe->EndCallback(now, now + 150);
    }
  }
  clock_gettime(CLOCK_THREAD_CPUTIME_ID, &end);
  const double cpu_us = (end.tv_sec - start.tv_sec) * 1e6 + (end.tv_nsec - start.tv_nsec) / 1000.0;
  std::printf("enabled=%d blocks=%d thread_cpu_us=%.3f cpu_us_per_block=%.3f\n",
              diag::Enabled(), blocks, cpu_us, cpu_us / blocks);
  return 0;
}
#endif
}  // namespace

int main(int argc, char** argv) {
  if (argc > 1 && std::strcmp(argv[1], "--benchmark") == 0) {
#ifdef REX_RUNTIME_DIAG_STANDALONE
    return RunStandaloneBenchmark();
#else
    auto tokens = rex::thread::Semaphore::Create(0, 16);
    if (!tokens) return 2;
    CallbackFixture driver(tokens.get(), 6);
    timespec start{}, end{};
    clock_gettime(CLOCK_THREAD_CPUTIME_ID, &start);
    constexpr int blocks = 10000;
    for (int i = 0; i < blocks; ++i) {
      driver.Push();
      const auto pcm = driver.Request(driver.BlockBytes());
      if (pcm.size() != 1536 || !Take(tokens.get())) return 2;
    }
    clock_gettime(CLOCK_THREAD_CPUTIME_ID, &end);
    const double cpu_us = (end.tv_sec-start.tv_sec)*1e6 + (end.tv_nsec-start.tv_nsec)/1000.0;
    std::printf("enabled=%d blocks=%d thread_cpu_us=%.3f cpu_us_per_block=%.3f\n",
                diag::Enabled(), blocks, cpu_us, cpu_us/blocks);
    return 0;
#endif
  }
  const bool expected_enabled = argc > 1 && std::strcmp(argv[1], "--enabled") == 0;
  Check(diag::Enabled() == expected_enabled, "opt-in gate matches requested mode");
  std::shared_ptr<diag::AudioProbe> win_probe;
  std::shared_ptr<diag::AudioProbe> idle_probe;
  if (expected_enabled) {
    // Populate Window 1 right after Session creation (~1 s before the first periodic report)
    // so the 1-second reporter tick cannot split Window 1 setup across two snapshots.
    win_probe = diag::RegisterAudio(6, 6, 48000, 1024);
    idle_probe = diag::RegisterAudio(2, 2, 48000, 256);
    Check(win_probe != nullptr && idle_probe != nullptr,
          "enabled mode registers multi-window audio probes");
    if (win_probe && idle_probe) {
      const unsigned char pcm[] = {1, 2, 3, 4};
      win_probe->Submitted(100, pcm, sizeof(pcm), 5);
      win_probe->Submitted(55100, pcm, sizeof(pcm), 2);
      win_probe->BeginCallback(100, 6144);
      win_probe->BeginCallback(50100, 6144);
      win_probe->EndCallback(100, 3100);
      win_probe->SetQueueDepth(1);
      idle_probe->Submitted(100, pcm, sizeof(pcm), 4);
    }
  } else {
    Check(diag::RegisterAudio(6, 6, 48000, 1024) == nullptr &&
          diag::RegisterAudio(2, 2, 48000, 256) == nullptr,
          "disabled mode returns no audio probes");
  }
#ifndef REX_RUNTIME_DIAG_STANDALONE
  rex::audio::SetOutputGain(1.0f);
  rex::audio::SetSurroundMix({});
  REXCVAR_SET(audio_mute, false);
  for (uint8_t channels : {uint8_t{6}, uint8_t{2}}) {
    auto tokens = rex::thread::Semaphore::Create(0, 16);
    if (!tokens) return 2;
    CallbackFixture driver(tokens.get(), channels);
    Check((driver.Probe() != nullptr) == expected_enabled, "disabled mode creates no audio probe");
    auto pcm = driver.Request(0);
    Check(pcm.empty() && !Take(tokens.get()), "zero request writes no audio or semaphore token");
    pcm = driver.Request(driver.BlockBytes() * 2 + 1);
    Check(pcm.size() * sizeof(float) == static_cast<size_t>(driver.BlockBytes() * 3) && Silent(pcm),
          "partial empty request rounds to three silent blocks");
    Check(!Take(tokens.get()), "inserted silence releases no guest producer tokens");
    driver.Push(); driver.Push();
    if (auto* p = driver.Probe()) {
      Check(p->window_queue_min.load() == 0,
            "window keeps empty pull even after guest refills the queue");
    }
    pcm = driver.Request(driver.BlockBytes() * 3);
    const float scale = channels == 2 ? rex::audio::GetStereoFold().scale : 1.0f;
    Check(std::abs(pcm[0] - 0.125f * scale) < 0.00001f &&
          std::abs(pcm[1] + 0.25f * scale) < 0.00001f, "real callback converts BE planar front channels correctly");
    const size_t block_floats = driver.BlockBytes() / sizeof(float);
    Check(pcm[block_floats] == pcm[0] &&
          std::all_of(pcm.begin() + block_floats * 2, pcm.end(), [](float v) { return v == 0; }),
          "two queued blocks followed by genuine starvation silence");
    Check(Take(tokens.get()) && Take(tokens.get()) && !Take(tokens.get()),
          "callback releases exactly one token per consumed block");
    driver.Push();
    REXCVAR_SET(audio_mute, true);
    pcm = driver.Request(1);
    Check(pcm.size() == block_floats && Silent(pcm) && Take(tokens.get()) && !Take(tokens.get()),
          "muted partial request still consumes exactly one guest block");
    REXCVAR_SET(audio_mute, false);
    if (auto* p = driver.Probe()) {
      Check(p->submitted == 3 && p->consumed == 3 && p->queue_depth == 0 && p->queue_max == 2,
            "probe separates queue submission and consumption");
      Check(p->silence_blocks == 4 && p->muted_blocks == 1,
            "probe distinguishes inserted silence from intentional mute");
      Check(p->callbacks == 4 && p->requested_bytes == static_cast<uint64_t>(driver.BlockBytes() * 5 + 2),
            "probe records varying byte requests including zero request");
      Check(p->repeated_lag1 == 2 && p->put_failures == 0,
            "PCM repetition and put failures are counted independently");
      Check(p->silent_pcm_blocks == 0 && p->nonzero_repeated_lag1 == 2 &&
            p->nonzero_repeated_lag4 == 0 && p->pcm_samples == 3 * 256 * 6 &&
            p->pcm_nonfinite_samples == 0 && p->pcm_out_of_range_samples == 0 &&
            p->pcm_peak_bits == std::bit_cast<uint32_t>(0.25f),
            "real callback probe distinguishes non-silent repeats and valid source PCM");
    }
  }
#endif
  // Deterministic content/gap accounting, independent of scheduler variation.
  diag::AudioProbe model;
  const unsigned char a[] = {1,2,3}, b[] = {4,5,6}, c[] = {7,8,9}, d[] = {10,11,12};
  model.Submitted(100, a, sizeof(a), 1); model.Submitted(200, b, sizeof(b), 2);
  model.Submitted(300, c, sizeof(c), 3); model.Submitted(400, d, sizeof(d), 4);
  model.Submitted(700, a, sizeof(a), 5);
  Check(model.repeated_lag4 == 1 && model.repeated_lag1 == 0 && model.submit_gap_max_us == 300,
        "four-block repetition and maximum producer gap measured correctly");
  model.BeginCallback(100, 1); model.EndCallback(100, 130);
  model.BeginCallback(500, 0); model.EndCallback(500, 510);
  Check(model.callback_gap_max_us == 400 && model.callback_max_us == 30 && model.requested_bytes == 1,
        "callback gap and execution duration use separate counters");
  // A readers/writers stress check of the lock-free reporting fields.
  std::thread producer([&] { for (uint64_t i=0;i<10000;++i) model.Submitted(1000+i, a, sizeof(a), 1); });
  std::thread callback([&] { for (uint64_t i=0;i<10000;++i) { model.BeginCallback(1000+i, 24); model.consumed.fetch_add(1); } });
  while (model.consumed.load() != 10000) (void)model.submitted.load();
  producer.join(); callback.join();
  Check(model.submitted == 10005 && model.consumed == 10000, "concurrent probe accounting preserves counts");
  // Per-window audio diagnostics regression coverage.
  CheckSubmitThresholdBoundaries();
  CheckCallbackThresholdBoundaries();
  CheckWindowSnapshots();
  CheckConcurrentWindowConservation();
  if (expected_enabled && win_probe && idle_probe) {
    const unsigned char pcm[] = {1, 2, 3, 4};
    // Wait until TakeWindow() has completed its final atomic exchange (window_queue_max)
    // for Window 1, then allow idle_probe in the same Report() pass to finish.
    const auto deadline = std::chrono::steady_clock::now() + std::chrono::milliseconds(5000);
    while ((win_probe->window_submit_gap_max_us.load(std::memory_order_relaxed) != 0 ||
            win_probe->window_queue_max.load(std::memory_order_relaxed) != 0) &&
           std::chrono::steady_clock::now() < deadline) {
      std::this_thread::sleep_for(std::chrono::milliseconds(20));
    }
    Check(win_probe->window_submit_gap_max_us.load(std::memory_order_relaxed) == 0 &&
          win_probe->window_queue_max.load(std::memory_order_relaxed) == 0,
          "reporter thread flushed window 1 audio diagnostics");
    std::this_thread::sleep_for(std::chrono::milliseconds(20));
    win_probe->Submitted(60100, pcm, sizeof(pcm), 3);
    win_probe->BeginCallback(60100, 6144);
    win_probe->EndCallback(60100, 60300);
    win_probe->SetQueueDepth(2);
    win_probe->closed.store(true, std::memory_order_relaxed);
    idle_probe->closed.store(true, std::memory_order_relaxed);
  }
  if (expected_enabled) {
    diag::StageScope scope(diag::Stage::kGraphicsPipeline, 123, 456);
    std::this_thread::sleep_for(std::chrono::milliseconds(2));
    scope.Finish(0); scope.Finish(0);
    { diag::StageScope failure(diag::Stage::kShaderTranslation, 789); }
    std::vector<std::thread> writers;
    for (int t=0;t<4;++t) writers.emplace_back([] {
      for (int i=0;i<150;++i) { diag::StageScope timing(diag::Stage::kShaderModule); timing.Finish(0); }
    });
    for (auto& t : writers) t.join();
  }
  std::printf("Checks: %d/%d passed\n", checks-failed, checks);
  return failed ? 1 : 0;
}
