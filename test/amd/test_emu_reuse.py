import unittest
from tinygrad.runtime.autogen.amd.rdna3.ins import *
from tinygrad.helpers import dedup, DEBUG, Context
from tinygrad import UOp, Device
from tinygrad.uop.ops import Ops
from tinygrad.codegen import to_program
from test.mockgpu.amd.emu import lift, instruction_cache
from extra.gemm.amd_asm_matmul import Kernel

def get_prg(k:Kernel, n_waves:int=1) -> UOp:
  insts = k.finalize()
  renderer = Device["NULL"].renderer
  return to_program(lift(b"".join(x.to_bytes() for x in insts), "rdna3", renderer, (1, 1, 1, 32*n_waves, 1, 1, 0x19c, 0), "test_emu"), renderer)

def dedup_body(lst): return dedup([u.body for u in lst])

def get_calls(prg:UOp, name_prefix:str) -> list[UOp]:
  ret = [u for u in prg.src[0].toposort(enter_calls=True) if u.op is Ops.CALL and u.body.src[0].arg.name.startswith(name_prefix)]
  seen:set[UOp] = set()
  for i,u in enumerate(ret):
    if DEBUG >= 3:
      print(f"** emulated {name_prefix} match {i}")
      print("** args "+(", ".join([u.render_uir() for u in u.src_without_body])))
    if u.body not in seen:
      seen.add(u.body)
      if DEBUG >= 3: print(u.body.src[0].render_uir())
      if DEBUG >= 4: print(u.body.src[2].arg)
  return ret

def icache_size() -> int: return len(instruction_cache)

class TestEmuReuse(unittest.TestCase):
  def setUp(self): instruction_cache.clear()

  def test_reuse_vgpr(self):
    k = Kernel()
    k.emit(v_mov_b32_e32(v[3], v[4]))
    k.emit(v_mov_b32_e32(v[5], v[6]))
    k.emit(s_endpgm())
    prg = get_prg(k)
    v_mov_calls = get_calls(prg, "v_mov")
    self.assertEqual(len(v_mov_calls), 2)
    self.assertEqual(len(dedup_body(v_mov_calls)), 1)

  def test_reuse_imm(self):
    k = Kernel()
    k.emit(v_mov_b32_e32(v[3], v[4]))
    k.emit(v_mov_b32_e32(v[4], 10))
    k.emit(s_endpgm())
    prg = get_prg(k)
    # vgpr is a pointer operand, immediate is ALU
    v_mov_calls = get_calls(prg, "v_mov")
    self.assertEqual(len(v_mov_calls), 2)
    self.assertEqual(len(dedup_body(v_mov_calls)), 2)

  def test_instruction_cache_hit(self):
    k1 = Kernel()
    k1.emit(v_mov_b32_e32(v[3], v[4]))
    k1.emit(s_endpgm())
    p1 = get_prg(k1)
    n = icache_size()

    get_prg(k1)
    self.assertEqual(icache_size(), n)

    k2 = Kernel()
    k2.emit(v_mov_b32_e32(v[5], v[6]))
    k2.emit(s_endpgm())
    p2 = get_prg(k2)
    # TODO: instruction_cache is keyed by raw bytes, so different regs miss L1 (body still deduplicates)
    self.assertEqual(icache_size(), n + 1)
    self.assertEqual(len(dedup_body(get_calls(p1, "v_mov") + get_calls(p2, "v_mov"))), 1)

  def test_instruction_cache_literal(self):
    k1 = Kernel()
    k1.emit(v_mov_b32_e32(v[4], 10))
    k1.emit(s_endpgm())
    p1 = get_prg(k1)
    n = icache_size()

    k2 = Kernel()
    k2.emit(v_mov_b32_e32(v[3], 0x12345678))
    k2.emit(v_mov_b32_e32(v[4], 0xdeadbeef))
    k2.emit(s_endpgm())
    p2 = get_prg(k2)
    # TODO: instruction_cache is keyed by raw bytes, so different literals miss L1
    self.assertEqual(icache_size(), n + 2)
    self.assertEqual(len(dedup_body(get_calls(p1, "v_mov") + get_calls(p2, "v_mov"))), 1)

  def test_instruction_cache_modifiers(self):
    k1 = Kernel()
    k1.emit(v_add_f32_e64(v[0], v[1], v[2], neg=1))
    k1.emit(s_endpgm())
    p1 = get_prg(k1)
    n = icache_size()

    k2 = Kernel()
    k2.emit(v_add_f32_e64(v[3], v[4], v[5], neg=1))
    k2.emit(s_endpgm())
    p2 = get_prg(k2)
    # TODO: instruction_cache is keyed by raw bytes, so different regs miss L1
    self.assertEqual(icache_size(), n + 1)

    k3 = Kernel()
    k3.emit(v_add_f32_e64(v[0], v[1], v[2]))
    k3.emit(s_endpgm())
    p3 = get_prg(k3)
    self.assertEqual(icache_size(), n + 2)
    self.assertEqual(len(dedup_body(get_calls(p1, "v_add") + get_calls(p2, "v_add"))), 1)
    self.assertEqual(len(dedup_body(get_calls(p1, "v_add") + get_calls(p3, "v_add"))), 2)

  @Context(CHECK_OOB=0)
  def test_false_miss(self):
    k1 = Kernel()
    k1.emit(global_load_b32(vdst=v[0], addr=v[1:2], saddr=NULL))
    k1.emit(s_endpgm())
    p1 = get_prg(k1)
    n = icache_size()

    k2 = Kernel()
    k2.emit(global_load_b32(vdst=v[0], addr=v[1:2], saddr=NULL, slc=1))
    k2.emit(s_endpgm())
    p2 = get_prg(k2)
    self.assertEqual(icache_size(), n + 1)
    sink1, sink2 = get_calls(p1, "global_load")[0].body.src[0], get_calls(p2, "global_load")[0].body.src[0]
    self.assertEqual(sink1.src, sink2.src)
    self.assertEqual(sink1.arg.name, sink2.arg.name)
    self.assertEqual(len(dedup_body(get_calls(p1, "global_load") + get_calls(p2, "global_load"))), 1)

  def test_reuse_aliasing(self):
    # aliased ops share with each other, but not with non-aliased (restrict pointer safety)
    k = Kernel()
    k.emit(v_add_f32_e32(v[0], v[0], v[1]))
    k.emit(v_add_f32_e32(v[5], v[5], v[2]))
    k.emit(v_add_f32_e32(v[2], v[0], v[1]))
    k.emit(s_endpgm())
    prg = get_prg(k)
    v_add_calls = get_calls(prg, "v_add")
    self.assertEqual(len(v_add_calls), 3)
    self.assertEqual(len(dedup_body(v_add_calls[:2])), 1)
    self.assertEqual(len(dedup_body(v_add_calls)), 2)

  def test_block_and_waves_reuse(self):
    k1 = Kernel()
    k1.emit(v_add_f32_e32(v[2], v[0], v[1]))
    k1.emit(v_mul_f32_e32(v[3], v[2], v[0]))
    k1.emit(s_add_u32(s[4], s[2], s[3]))
    k1.emit(s_endpgm())

    k2 = Kernel()
    k2.emit(v_add_f32_e32(v[10], v[5], v[2]))
    k2.emit(v_mul_f32_e32(v[1], v[10], v[5]))
    k2.emit(s_add_u32(s[9], s[7], s[4]))
    k2.emit(s_endpgm())

    for n_waves in (1, 2):
      p1, p2 = get_prg(k1, n_waves=n_waves), get_prg(k2, n_waves=n_waves)
      self.assertEqual(len(dedup_body(get_calls(p1, "emu_block") + get_calls(p2, "emu_block"))), 1)
      self.assertEqual(len(dedup_body(get_calls(p1, "emu_waves") + get_calls(p2, "emu_waves"))), 1)

  def test_diamond_cfg_block_reuse(self):
    # two branches at different PCs with the same instruction stream on different registers share emu_block and emu_waves
    k = Kernel()
    k.emit(s_cmp_eq_u32(s[4], 0))
    k.emit(s_cbranch_scc0(simm16=3))
    k.emit(v_add_f32_e32(v[2], v[0], v[1]))
    k.emit(v_mul_f32_e32(v[3], v[2], v[0]))
    k.emit(s_branch(simm16=3))
    k.emit(v_add_f32_e32(v[10], v[5], v[2]))
    k.emit(v_mul_f32_e32(v[1], v[10], v[5]))
    k.emit(s_branch(simm16=0))
    k.emit(s_endpgm())
    prg = get_prg(k, n_waves=2)
    blocks, waves = get_calls(prg, "emu_block"), get_calls(prg, "emu_waves")
    self.assertEqual(len(waves), 4)
    self.assertEqual(len(dedup_body(waves)), 3)
    self.assertEqual(len(dedup_body(blocks)), 3)

  def test_reuse_order_independent(self):
    k1 = Kernel()
    k1.emit(v_mov_b32_e32(v[3], v[4]))
    k1.emit(v_mov_b32_e32(v[4], 10))
    k1.emit(s_endpgm())

    k2 = Kernel()
    k2.emit(v_mov_b32_e32(v[4], 10))
    k2.emit(v_mov_b32_e32(v[3], v[4]))
    k2.emit(s_endpgm())

    p1, p2 = get_prg(k1), get_prg(k2)
    self.assertEqual(len(dedup_body(get_calls(p1, "v_mov") + get_calls(p2, "v_mov"))), 2)

  def test_reuse_scalar_reads_as_alu(self):
    # Read-only scalar sources (SGPR, inline const, 32-bit literal, NULL) are passed as AddrSpace.ALU
    # values, so all four share 1 body; same for aliased vs non-aliased SOP2.
    k = Kernel()
    k.emit(v_mov_b32_e32(v[0], s[4]))
    k.emit(v_mov_b32_e32(v[1], 10))
    k.emit(v_mov_b32_e32(v[2], 0x12345678))
    k.emit(v_mov_b32_e32(v[3], NULL))
    k.emit(s_add_u32(s[0], s[0], s[1]))
    k.emit(s_add_u32(s[2], s[0], 10))
    k.emit(s_endpgm())
    prg = get_prg(k)
    self.assertEqual(len(dedup_body(get_calls(prg, "v_mov"))), 1)
    self.assertEqual(len(dedup_body(get_calls(prg, "s_add"))), 1)

  def test_reuse_ds_swizzle_and_permute(self):
    k = Kernel()
    k.emit(ds_swizzle_b32(vdst=v[0], addr=v[1], offset0=0x1f, offset1=0x04))
    k.emit(ds_swizzle_b32(vdst=v[2], addr=v[3], offset0=0x10, offset1=0x80))
    k.emit(ds_bpermute_b32(vdst=v[4], addr=v[5], data0=v[6], offset0=0))
    k.emit(ds_bpermute_b32(vdst=v[7], addr=v[8], data0=v[9], offset0=16))
    k.emit(ds_permute_b32(vdst=v[10], addr=v[11], data0=v[12], offset0=0))
    k.emit(ds_permute_b32(vdst=v[13], addr=v[14], data0=v[15], offset0=16))
    k.emit(s_endpgm())
    prg = get_prg(k)
    for prefix in ("ds_swizzle", "ds_bpermute", "ds_permute"):
      calls = get_calls(prg, prefix)
      self.assertEqual(len(calls), 2)
      self.assertEqual(len(dedup_body(calls)), 1)

  @Context(CHECK_OOB=0)
  def test_reuse_mem_ops(self):
    k = Kernel()
    k.emit(ds_load_b128(vdst=v[0:3], addr=v[4], offset0=0))
    k.emit(ds_load_b128(vdst=v[8:11], addr=v[12], offset0=16))
    k.emit(global_load_b128(vdst=v[16:19], addr=v[20], saddr=s[0:1], offset=0))
    k.emit(global_load_b128(vdst=v[24:27], addr=v[28], saddr=s[2:3], offset=32))
    k.emit(global_store_b32(addr=v[20], data=v[0], saddr=s[0:1], offset=0))
    k.emit(global_store_b32(addr=v[28], data=v[8], saddr=s[2:3], offset=16))
    k.emit(scratch_load_b32(vdst=v[30], addr=v[31], saddr=NULL, offset=0, sve=1))
    k.emit(scratch_load_b32(vdst=v[32], addr=v[33], saddr=NULL, offset=16, sve=1))
    k.emit(scratch_store_b32(addr=v[31], data=v[30], saddr=NULL, offset=0, sve=1))
    k.emit(scratch_store_b32(addr=v[33], data=v[32], saddr=NULL, offset=16, sve=1))
    k.emit(s_endpgm())
    prg = get_prg(k)
    for prefix in ("ds_load_b128", "global_load_b128", "global_store_b32", "scratch_load_b32", "scratch_store_b32"):
      calls = get_calls(prg, prefix)
      self.assertEqual(len(calls), 2)
      self.assertEqual(len(dedup_body(calls)), 1)

  def test_reuse_vopd_and_wmma(self):
    k = Kernel()
    k.emit(VOPD(VOPDOp.V_DUAL_MUL_F32, VOPDOp.V_DUAL_MUL_F32, vdstx=v[0], vdsty=v[1], srcx0=v[2], vsrcx1=v[3], srcy0=v[4], vsrcy1=v[5]))
    k.emit(VOPD(VOPDOp.V_DUAL_MUL_F32, VOPDOp.V_DUAL_MUL_F32, vdstx=v[6], vdsty=v[7], srcx0=v[8], vsrcx1=v[9], srcy0=v[10], vsrcy1=v[11]))
    k.emit(v_wmma_f32_16x16x16_f16(v[16:23], v[24:31], v[32:39], v[40:47]))
    k.emit(v_wmma_f32_16x16x16_f16(v[48:55], v[56:63], v[64:71], v[72:79]))
    k.emit(s_endpgm())
    prg = get_prg(k)
    for prefix in ("v_dual_mul", "v_wmma"):
      calls = get_calls(prg, prefix)
      self.assertEqual(len(calls), 2)
      self.assertEqual(len(dedup_body(calls)), 1)

  def test_instruction_cache_different_regs(self):
    k1 = Kernel()
    k1.emit(v_perm_b32(v[0], v[1], v[2], v[3]))
    k1.emit(v_mov_b32_e32(v[4], v[5]))
    k1.emit(v_cndmask_b32_e32(v[6], v[7], v[8]))
    k1.emit(v_fma_mixlo_f16(v[9], v[10], v[11], v[12]))
    k1.emit(s_endpgm())
    get_prg(k1)
    n = icache_size()

    k2 = Kernel()
    k2.emit(v_perm_b32(v[13], v[14], v[15], v[16]))
    k2.emit(v_mov_b32_e32(v[17], v[18]))
    k2.emit(v_cndmask_b32_e32(v[19], v[20], v[21]))
    k2.emit(v_fma_mixlo_f16(v[22], v[23], v[24], v[25]))
    k2.emit(s_endpgm())
    get_prg(k2)
    # TODO: instruction_cache is keyed by raw bytes, so different regs miss L1
    self.assertEqual(icache_size(), n + 4)

  @Context(CHECK_OOB=0)
  def test_instruction_cache_different_imms(self):
    k1 = Kernel()
    k1.emit(v_mov_b32_e32(v[0], 0x11111111))
    k1.emit(v_perm_b32(v[1], v[2], v[3], 0x05040100))
    k1.emit(global_load_b128(vdst=v[4:7], addr=v[8], saddr=s[0:1], offset=0))
    k1.emit(ds_load_b128(vdst=v[12:15], addr=v[16], offset0=0))
    k1.emit(s_endpgm())
    get_prg(k1)
    n = icache_size()

    k2 = Kernel()
    k2.emit(v_mov_b32_e32(v[20], 0x22222222))
    k2.emit(v_perm_b32(v[21], v[22], v[23], 0x07060302))
    k2.emit(global_load_b128(vdst=v[24:27], addr=v[28], saddr=s[2:3], offset=16))
    k2.emit(ds_load_b128(vdst=v[32:35], addr=v[36], offset0=16))
    k2.emit(s_endpgm())
    get_prg(k2)
    # TODO: instruction_cache is keyed by raw bytes, so different imms miss L1
    self.assertEqual(icache_size(), n + 4)

  @Context(CHECK_OOB=0)
  def test_instruction_cache_ds_and_wmma(self):
    k1 = Kernel()
    k1.emit(ds_swizzle_b32(vdst=v[0], addr=v[1], offset0=0x1f, offset1=0x04))
    k1.emit(ds_bpermute_b32(vdst=v[2], addr=v[3], data0=v[4], offset0=0))
    k1.emit(scratch_load_b32(vdst=v[5], addr=v[6], saddr=NULL, offset=0, sve=1))
    k1.emit(v_wmma_f32_16x16x16_f16(v[16:23], v[24:31], v[32:39], v[40:47]))
    k1.emit(s_endpgm())
    get_prg(k1)
    n = icache_size()

    k2 = Kernel()
    k2.emit(ds_swizzle_b32(vdst=v[8], addr=v[9], offset0=0x10, offset1=0x80))
    k2.emit(ds_bpermute_b32(vdst=v[10], addr=v[11], data0=v[12], offset0=16))
    k2.emit(scratch_load_b32(vdst=v[13], addr=v[14], saddr=NULL, offset=16, sve=1))
    k2.emit(v_wmma_f32_16x16x16_f16(v[48:55], v[56:63], v[64:71], v[72:79]))
    k2.emit(s_endpgm())
    get_prg(k2)
    # TODO: instruction_cache is keyed by raw bytes, so different regs/imms miss L1
    self.assertEqual(icache_size(), n + 4)

  def test_reuse_sgpr_load(self):
    k = Kernel()
    k.emit(s_mov_b32(s[3], s[2]))
    k.emit(s_mov_b32(s[4], s[2]))
    k.emit(s_mov_b32(s[2], 1))
    k.emit(s_mov_b32(s[5], s[2]))
    k.emit(s_mov_b32(s[6], s[2]))
    k.emit(s_endpgm())
    prg = get_prg(k)
    emu_block_src = get_calls(prg, "emu_block")[0].body.src[2].arg.split("\n")
    assert len([s for s in emu_block_src if "= (*(r1_1+0))" in s]) == 2

if __name__ == "__main__":
  unittest.main()
