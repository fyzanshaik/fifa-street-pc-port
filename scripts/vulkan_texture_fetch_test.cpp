// Exercise the SDK translator using synthetic guest microcode, with no game data
// or Vulkan device. Evaluate only its emitted integer texture-size expressions;
// this deliberately fails closed if translation stops using the understood ops.
#include <rex/cvar.h>
#include <rex/graphics/pipeline/shader/spirv_translator.h>

#include <algorithm>
#include <array>
#include <cstdint>
#include <vector>
#include <cstring>
#include <iostream>
#include <optional>
#include <stdexcept>
#include <unordered_map>

using namespace rex::graphics;

namespace {
struct Instruction {
  spv::Op op;
  std::vector<uint32_t> args;
};
struct Value {
  uint32_t value;
  bool uses_size_word = false;
};

class SizeExpressions {
 public:
  explicit SizeExpressions(const std::vector<uint8_t>& binary) {
    if (binary.size() < 20 || binary.size() % 4) throw std::runtime_error("Invalid SPIR-V size");
    std::vector<uint32_t> words(binary.size() / 4);
    std::memcpy(words.data(), binary.data(), binary.size());
    if (words[0] != spv::MagicNumber) throw std::runtime_error("Invalid SPIR-V magic");
    for (size_t offset = 5; offset < words.size();) {
      uint32_t count = words[offset] >> 16;
      if (!count || offset + count > words.size()) throw std::runtime_error("Invalid SPIR-V instruction");
      auto op = static_cast<spv::Op>(words[offset] & 0xFFFF);
      std::vector<uint32_t> args(words.begin() + offset + 1, words.begin() + offset + count);
      if (op == spv::OpName && args.size() >= 2) {
        const char* name = reinterpret_cast<const char*>(args.data() + 1);
        if (std::memchr(name, 0, (args.size() - 1) * 4) &&
            std::strcmp(name, "xe_uniform_fetch_constants") == 0) fetch_uniform_ = args[0];
      }
      switch (op) {
        case spv::OpConstant:
        case spv::OpAccessChain:
        case spv::OpLoad:
        case spv::OpBitFieldUExtract:
        case spv::OpIEqual:
        case spv::OpSelect:
        case spv::OpIAdd:
        case spv::OpConvertUToF:
          if (args.size() < 2) throw std::runtime_error("Missing SPIR-V result ID");
          nodes_.emplace(args[1], Instruction{op, args});
          if (op == spv::OpConvertUToF) conversions_.push_back(args[1]);
          break;
        default: break;
      }
      if (op == spv::OpFDiv || op == spv::OpFMul) {
        if (args.size() != 4) throw std::runtime_error("Invalid float arithmetic");
        arithmetic_inputs_.push_back(args[2]);
        arithmetic_inputs_.push_back(args[3]);
      }
      offset += count;
    }
    if (!fetch_uniform_) throw std::runtime_error("No fetch constant uniform in synthetic shader");
  }

  std::array<uint32_t, 2> Evaluate(uint32_t word2, uint32_t word5, uint32_t fetch_index) const {
    std::vector<uint32_t> sizes;
    for (uint32_t id : conversions_) {
      const auto& node = nodes_.at(id);
      auto value = Eval(node.args.at(2), word2, word5, fetch_index);
      if (!value || !value->uses_size_word) continue;
      if (std::find(arithmetic_inputs_.begin(), arithmetic_inputs_.end(), id) == arithmetic_inputs_.end()) {
        throw std::runtime_error("Decoded size is not consumed by coordinate arithmetic");
      }
      sizes.push_back(value->value);
    }
    if (sizes.size() != 2) throw std::runtime_error("Expected exactly width and height size expressions");
    return {sizes[0], sizes[1]};
  }

 private:
  std::optional<Value> Eval(uint32_t id, uint32_t word2, uint32_t word5,
                            uint32_t fetch_index, unsigned depth = 0) const {
    if (depth > 32) throw std::runtime_error("SPIR-V expression too deep");
    auto found = nodes_.find(id);
    if (found == nodes_.end()) return std::nullopt;
    const auto& n = found->second;
    auto eval = [&](size_t i) { return Eval(n.args.at(i), word2, word5, fetch_index, depth + 1); };
    if (n.op == spv::OpConstant) return Value{n.args.at(2)};
    if (n.op == spv::OpLoad) {
      auto pointer = nodes_.find(n.args.at(2));
      if (pointer == nodes_.end()) return std::nullopt;
      const auto& p = pointer->second;
      if (p.op != spv::OpAccessChain || p.args.size() != 6 || p.args[2] != fetch_uniform_) return std::nullopt;
      auto member = Eval(p.args[3], word2, word5, fetch_index, depth + 1);
      auto vector = Eval(p.args[4], word2, word5, fetch_index, depth + 1);
      auto component = Eval(p.args[5], word2, word5, fetch_index, depth + 1);
      if (!member || !vector || !component || member->value || component->value > 3) return std::nullopt;
      uint32_t word = vector->value * 4 + component->value;
      if (word == fetch_index * 6 + 2) return Value{word2, true};
      if (word == fetch_index * 6 + 5) return Value{word5};
      return std::nullopt;
    }
    auto a = eval(2);
    if (!a) return std::nullopt;
    if (n.op == spv::OpSelect) {
      auto selected = eval(a->value ? 3 : 4);
      if (!selected) return std::nullopt;
      return Value{selected->value, a->uses_size_word || selected->uses_size_word};
    }
    auto b = eval(3);
    if (!b) return std::nullopt;
    bool depends = a->uses_size_word || b->uses_size_word;
    if (n.op == spv::OpIAdd) return Value{a->value + b->value, depends};
    if (n.op == spv::OpIEqual) return Value{a->value == b->value, depends};
    if (n.op == spv::OpBitFieldUExtract) {
      auto count = eval(4);
      if (!count || b->value >= 32 || count->value == 0 || count->value > 32 - b->value) return std::nullopt;
      uint32_t mask = count->value == 32 ? UINT32_MAX : (1u << count->value) - 1;
      return Value{(a->value >> b->value) & mask, depends || count->uses_size_word};
    }
    return std::nullopt;
  }

  uint32_t fetch_uniform_ = 0;
  std::unordered_map<uint32_t, Instruction> nodes_;
  std::vector<uint32_t> conversions_;
  std::vector<uint32_t> arithmetic_inputs_;
};

enum class Coordinates { kUnnormalized, kNormalizedOffsets, kWeights };
SizeExpressions Translate(xenos::FetchOpDimension dimension, Coordinates coordinates, uint32_t index) {
  // One EXEC_END executes the fetch at instruction 1, followed by a CF NOP.
  // Bit encodings follow SDK ucode.h; the real analyzer/parser consumes them.
  uint32_t opcode = static_cast<uint32_t>(coordinates == Coordinates::kWeights
      ? ucode::FetchOpcode::kGetTextureWeights : ucode::FetchOpcode::kTextureFetch);
  uint32_t word0 = opcode | (index << 20) | (4u << 26);
  if (coordinates == Coordinates::kUnnormalized) word0 |= 1u << 25;
  uint32_t word2 = static_cast<uint32_t>(dimension) << 14;
  if (coordinates == Coordinates::kNormalizedOffsets) word2 |= (1u << 16) | (1u << 21);
  // xy result; z/w are keep-masked (7), so getWeights requests no unsupported W.
  uint32_t code[] = {1u | (1u << 12) | (1u << 16), 2u << 12, 0,
                     word0, 0xFC8u, word2};
  Shader shader(xenos::ShaderType::kPixel, 1, code, std::size(code), std::endian::native);
  rex::string::StringBuffer disasm;
  shader.AnalyzeUcode(disasm);
  SpirvShaderTranslator translator(SpirvShaderTranslator::Features(false), false, false, false);
  auto* translation = shader.GetOrCreateTranslation(translator.GetDefaultPixelShaderModification(1));
  if (!translator.TranslateAnalyzedShader(*translation) || !translation->is_valid()) {
    throw std::runtime_error("Synthetic shader translation failed: " + shader.ucode_disassembly());
  }
  return SizeExpressions(translation->translated_binary());
}
}  // namespace

int main() {
  try {
    const bool has_toggle = rex::cvar::GetFlagInfo("vulkan_fix_2d_fetch_of_3d_size") != nullptr;
    if (has_toggle && !rex::cvar::Query<bool>("vulkan_fix_2d_fetch_of_3d_size")) {
      throw std::runtime_error("Decoder feature switch must default to enabled");
    }
    size_t cases = 0;
    size_t failures = 0;
    // Off reproduces the previous decoder and proves the switch controls output.
    for (bool enabled : {true, false}) {
      if (!enabled && !has_toggle) continue;
      if (has_toggle && !rex::cvar::SetFlagByName("vulkan_fix_2d_fetch_of_3d_size", enabled ? "true" : "false")) {
        throw std::runtime_error("Cannot set decoder feature switch");
      }
      for (auto dimension : {xenos::FetchOpDimension::k2D, xenos::FetchOpDimension::kCube}) {
        for (auto coordinates : {Coordinates::kUnnormalized, Coordinates::kNormalizedOffsets, Coordinates::kWeights}) {
          for (uint32_t index : {0u, 7u}) {
            auto expressions = Translate(dimension, coordinates, index);
            for (uint32_t data_dimension : {0u, 1u, 2u, 3u}) {
              bool packing3d = data_dimension == 2 && dimension == xenos::FetchOpDimension::k2D;
              const std::array<std::array<uint32_t, 3>, 4> sizes = packing3d
                  ? std::array<std::array<uint32_t, 3>, 4>{{{256, 32, 8}, {1, 1, 1}, {2048, 2048, 1024}, {257, 129, 17}}}
                  : std::array<std::array<uint32_t, 3>, 4>{{{256, 32, 1}, {1, 1, 1}, {8192, 8192, 1}, {4097, 2049, 1}}};
              for (auto size : sizes) {
                uint32_t bits = packing3d ? 11 : 13;
                uint32_t packed = (size[0] - 1) | ((size[1] - 1) << bits) | ((size[2] - 1) << (2 * bits));
                // Unrelated bits surround the dimension field in word 5.
                auto actual = expressions.Evaluate(packed, 0xFFFFF9FFu | (data_dimension << 9), index);
                std::array<uint32_t, 2> expected = {size[0], size[1]};
                if (packing3d && !enabled) expected = {(packed & 8191) + 1, ((packed >> 13) & 8191) + 1};
                ++cases;
                if (actual != expected) {
                  if (failures++ < 8) std::cerr << "FAIL enabled=" << enabled << " fetch=" << unsigned(dimension)
                      << " coordinates=" << unsigned(coordinates) << " index=" << index
                      << " data_dimension=" << data_dimension << " size=" << size[0] << 'x' << size[1]
                      << " got=" << actual[0] << 'x' << actual[1]
                      << " expected=" << expected[0] << 'x' << expected[1] << '\n';
                }
              }
            }
          }
        }
      }
    }
    std::cout << cases << " generated-SPIR-V size cases, " << failures << " failures; feature toggle "
              << (has_toggle ? "tested on/off" : "absent (legacy translator)") << '\n';
    if (failures) std::cerr << "TEXTURE_SIZE_REGRESSION: generated dimensions mismatch\n";
    return failures ? 1 : 0;
  } catch (const std::exception& error) {
    std::cerr << "FAIL: " << error.what() << '\n';
    return 2;
  }
}
