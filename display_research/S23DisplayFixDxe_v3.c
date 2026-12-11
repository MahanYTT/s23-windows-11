/** @file
  S23DisplayFixDxe.c - Samsung Galaxy S23 (dm1q / SM8550-AC) Command-Mode Display Auto-Refresh & Wake Fix v4

  1. Ensures apps-smmu@15000000 MDP Context Bank (SID 0x1C00..0x1C04) is in Stage-1 Identity
     Pass-Through (SCTLR=0x000000E0, M=0, FSR cleared) so DXE Heap allocations at 0xBAB00000+
     never corrupt XBL TTBR0 page tables or trigger MDP underflow (0xFF00FF purple/RGB stripes).
  2. Full 5-register SM8550 G116Gate on DISP_CC (0x0AF00000).
  3. Verifies and heals MDP VIG0 (0x0AE05000) and VIG1 (0x0AE07000) linear 32bpp scanout from
     0xB8000000 (stride 4320 = 0x10E0, format 0x000237FF, unpack 0x03020001, op_mode 0).
  4. Arms TEAR_CHECK_EN (0x0AE36284=1) and AUTOREFRESH_CONFIG (0x0AE362B4=0x80000002) and kicks
     CTL_0_START (0x0AE1601C=1) before sampling frame/TE deltas, then checks panel state via
     DSI0 BTA (0x04 RDDID, 0x0A POWER_MODE, 0x52 BRIGHTNESS) and wakes S6E3FAC via DSI0 TPG-FIFO
     (including MIPI_DSI_COMPRESSION_MODE 0x07=0x01 and CASET/PASET) only when asleep, dimmed, or stalled.
**/

#include <Uefi.h>
#include <Guid/EventGroup.h>
#include <Library/ArmLib.h>
#include <Library/DebugLib.h>
#include <Library/IoLib.h>
#include <Library/UefiBootServicesTableLib.h>

#define APPS_SMMU_BASE                    0x15000000ULL
#define APPS_SMMU_GR0_sGFSR               (APPS_SMMU_BASE + 0x0048ULL)
#define APPS_SMMU_GR0_ID0                 (APPS_SMMU_BASE + 0x0020ULL)
#define APPS_SMMU_GR0_ID1                 (APPS_SMMU_BASE + 0x0024ULL)
#define APPS_SMMU_GR0_TLBIALLNSNH         (APPS_SMMU_BASE + 0x0070ULL)
#define APPS_SMMU_GR0_sTLBGSTATUS         (APPS_SMMU_BASE + 0x0074ULL)
#define APPS_SMMU_GR0_SMR(n)              (APPS_SMMU_BASE + 0x0800ULL + ((UINT64)(n) * 4ULL))
#define APPS_SMMU_GR0_S2CR(n)             (APPS_SMMU_BASE + 0x0C00ULL + ((UINT64)(n) * 4ULL))

#define DISP_CC_BASE                      0x0AF00000ULL
#define DISP_CC_MDSS_CORE_BCR             (DISP_CC_BASE + 0x8000ULL)
#define DISP_CC_MDSS_MDP_CLK_CBCR         (DISP_CC_BASE + 0x800CULL)
#define DISP_CC_MDSS_ESC0_CLK_CBCR        (DISP_CC_BASE + 0x8038ULL)
#define DISP_CC_MDSS_AHB_CLK_CBCR         (DISP_CC_BASE + 0x80A4ULL)
#define DISP_CC_MDSS_CORE_GDSCR           (DISP_CC_BASE + 0x9000ULL)
#define DISP_CC_MDSS_CORE_CFG_GDSCR       (DISP_CC_BASE + 0x9004ULL)

#define MDSS_BASE                         0x0AE00000ULL
#define MDSS_HW_VERSION                   (MDSS_BASE + 0x00000ULL)
#define MDP_VP_0_VIG_0_BASE               (MDSS_BASE + 0x05000ULL)
#define MDP_VP_0_VIG_1_BASE               (MDSS_BASE + 0x07000ULL)
#define MDP_SSPP_SRC_SIZE                 0x00ULL
#define MDP_SSPP_SRC_IMG_SIZE             0x04ULL
#define MDP_SSPP_SRC_XY                   0x08ULL
#define MDP_SSPP_OUT_SIZE                 0x0CULL
#define MDP_SSPP_OUT_XY                   0x10ULL
#define MDP_SSPP_SRC0_ADDR                0x14ULL
#define MDP_SSPP_SRC_YSTRIDE0             0x24ULL
#define MDP_SSPP_SRC_FORMAT               0x30ULL
#define MDP_SSPP_SRC_UNPACK               0x34ULL
#define MDP_SSPP_SRC_OP_MODE              0x38ULL

#define MDP_CTL_0_FLUSH                   (MDSS_BASE + 0x16018ULL)
#define MDP_CTL_0_START                   (MDSS_BASE + 0x1601CULL)

/* INTF_1 @ MDSS + 0x36000 */
#define MDP_INTF_1_FLC_EN                 (MDSS_BASE + 0x360A8ULL)
#define MDP_INTF_1_FRAME_COUNT            (MDSS_BASE + 0x360ACULL)
#define MDP_INTF_1_UNDERRUN_COUNT         (MDSS_BASE + 0x36268ULL)
#define MDP_INTF_1_TEAR_CHECK_EN          (MDSS_BASE + 0x36284ULL)
#define MDP_INTF_1_SYNC_VSYNC             (MDSS_BASE + 0x36288ULL)
#define MDP_INTF_1_TEAR_INT_COUNT         (MDSS_BASE + 0x36298ULL)
#define MDP_INTF_1_AUTOREFRESH_CONFIG     (MDSS_BASE + 0x362B4ULL)
#define MDP_INTF_1_AUTOREFRESH_STATUS     (MDSS_BASE + 0x362C0ULL)

/* DSI0_CTRL @ MDSS + 0x94000 */
#define DSI0_BASE                         (MDSS_BASE + 0x94000ULL)
#define DSI0_CTRL                         (DSI0_BASE + 0x004ULL)
#define DSI0_STATUS                       (DSI0_BASE + 0x008ULL)
#define DSI0_CMD_MODE_DMA_CTRL            (DSI0_BASE + 0x03CULL)
#define DSI0_DMA_CMD_LENGTH               (DSI0_BASE + 0x04CULL)
#define DSI0_RDBK_DATA0                   (DSI0_BASE + 0x06CULL)
#define DSI0_CMD_MODE_DMA_SW_TRIGGER      (DSI0_BASE + 0x090ULL)
#define DSI0_INT_CTRL                     (DSI0_BASE + 0x110ULL)
#define DSI0_TPG_MAIN_CONTROL             (DSI0_BASE + 0x15CULL)
#define DSI0_TPG_DMA_FIFO_DATA            (DSI0_BASE + 0x17CULL)
#define DSI0_RDBK_DATA_CTRL               (DSI0_BASE + 0x1D4ULL)
#define DSI0_TPG_DMA_FIFO_RESET           (DSI0_BASE + 0x1ECULL)
#define DSI0_CMD_COMPRESSION_MODE_CTRL    (DSI0_BASE + 0x2A8ULL)

#define AUTOREFRESH_ENABLE_60HZ           0x80000002U
#define S23_FB_PHYS_ADDR                  0xB8000000U
#define S23_FB_STRIDE_BYTES               0x000010E0U

#ifndef S23_ENABLE_DSI_TPG_WAKE
#define S23_ENABLE_DSI_TPG_WAKE           1
#endif

STATIC EFI_EVENT  mRefreshTimer    = NULL;
STATIC EFI_EVENT  mExitBootEvent   = NULL;
STATIC UINT32     mLastFrameCount  = 0;
STATIC UINT32     mLastTeIntCnt    = 0;
STATIC UINT32     mLastArStatus    = 0;
STATIC BOOLEAN    mHaveSample      = FALSE;
STATIC BOOLEAN    mObservedTicking = FALSE;
STATIC UINT32     mStallStreak     = 0;

STATIC UINT32
Rd32 (
  IN UINT64  Addr
  )
{
  UINT32  Val;

  ArmDataMemoryBarrier ();
  Val = MmioRead32 ((UINTN)Addr);
  ArmDataMemoryBarrier ();
  return Val;
}

STATIC VOID
Wr32 (
  IN UINT64  Addr,
  IN UINT32  Val
  )
{
  ArmDataMemoryBarrier ();
  MmioWrite32 ((UINTN)Addr, Val);
  ArmDataMemoryBarrier ();
}

STATIC VOID
DelayMs (
  IN UINT32  Ms
  )
{
  UINT32  I;

  for (I = 0; I < Ms; I++) {
    gBS->Stall (1000);
  }
}

STATIC VOID
EnsureAppsSmmuMdpIdentityPassThrough (
  IN BOOLEAN  VerboseLog
  )
{
  UINT32  Id0;
  UINT32  Id1;
  UINT32  NumSmr;
  UINT32  NumCb;
  UINT32  PgSz;
  UINT32  NumPages;
  UINT64  CbBase;
  UINT32  I;
  BOOLEAN NeedTlbSync = FALSE;

  Id0 = Rd32 (APPS_SMMU_GR0_ID0);
  Id1 = Rd32 (APPS_SMMU_GR0_ID1);
  if ((Id0 == 0U) || (Id0 == 0xFFFFFFFFU) || (Id1 == 0U) || (Id1 == 0xFFFFFFFFU)) {
    return;
  }

  NumSmr   = Id0 & 0xFFU;
  NumCb    = Id1 & 0xFFU;
  PgSz     = ((Id1 & (1U << 31)) != 0U) ? 0x10000U : 0x1000U;
  NumPages = 1U << (((Id1 >> 28) & 7U) + 1U);
  CbBase   = APPS_SMMU_BASE + ((UINT64)NumPages * (UINT64)PgSz);

  if ((NumSmr == 0U) || (NumSmr > 128U) || (NumCb == 0U) || (NumCb > 128U)) {
    return;
  }

  for (I = 0; I < NumSmr; I++) {
    UINT32  Smr     = Rd32 (APPS_SMMU_GR0_SMR (I));
    UINT32  SmrId   = Smr & 0x7FFFU;
    UINT32  SmrMask = (Smr >> 16) & 0x7FFFU;
    UINT32  S2cr;
    UINT32  CbIdx;
    UINT64  CbAddr;
    UINT32  SctlrBefore;
    UINT32  FsrBefore;

    if ((Smr & 0x80000000U) == 0U) {
      continue;
    }

    if (((0x1C00U & ~SmrMask) != (SmrId & ~SmrMask)) &&
        ((0x1C01U & ~SmrMask) != (SmrId & ~SmrMask)) &&
        ((0x1C04U & ~SmrMask) != (SmrId & ~SmrMask))) {
      continue;
    }

    S2cr  = Rd32 (APPS_SMMU_GR0_S2CR (I));
    CbIdx = S2cr & 0xFFU;
    if (CbIdx >= NumCb) {
      continue;
    }

    CbAddr      = CbBase + ((UINT64)CbIdx * (UINT64)PgSz);
    SctlrBefore = Rd32 (CbAddr + 0x000ULL);
    FsrBefore   = Rd32 (CbAddr + 0x058ULL);

    if (((S2cr >> 16) & 3U) != 0U) {
      Wr32 (APPS_SMMU_GR0_S2CR (I), CbIdx);
      NeedTlbSync = TRUE;
    }

    if (((SctlrBefore & 1U) != 0U) || (SctlrBefore != 0x000000E0U) || (FsrBefore != 0U)) {
      Wr32 (CbAddr + 0x000ULL, 0x000000E0U);
      Wr32 (CbAddr + 0x020ULL, 0U);
      Wr32 (CbAddr + 0x024ULL, 0U);
      Wr32 (CbAddr + 0x028ULL, 0U);
      Wr32 (CbAddr + 0x02CULL, 0U);
      Wr32 (CbAddr + 0x030ULL, 0U);
      if (FsrBefore != 0U) {
        Wr32 (CbAddr + 0x058ULL, FsrBefore);
      }
      NeedTlbSync = TRUE;
    }

    if (VerboseLog) {
      DEBUG ((DEBUG_WARN,
        "S23DisplayFixDxe v4: SMMU SMR[%u]=0x%08X S2CR=0x%08X CB%u SCTLR=0x%08X->0x%08X FSR=0x%08X sGFSR=0x%08X\n",
        I, Smr, Rd32 (APPS_SMMU_GR0_S2CR (I)), CbIdx, SctlrBefore,
        Rd32 (CbAddr + 0x000ULL), FsrBefore, Rd32 (APPS_SMMU_GR0_sGFSR)));
    }
  }

  if (NeedTlbSync) {
    Wr32 (APPS_SMMU_GR0_TLBIALLNSNH, 0U);
    for (I = 0; I < 1000U; I++) {
      if ((Rd32 (APPS_SMMU_GR0_sTLBGSTATUS) & 1U) == 0U) {
        break;
      }
      gBS->Stall (1);
    }
  }
}

STATIC VOID
VerifyAndHealMdpVigPipes (
  IN BOOLEAN  VerboseLog
  )
{
  UINT32   V0Sz   = Rd32 (MDP_VP_0_VIG_0_BASE + MDP_SSPP_SRC_SIZE);
  UINT32   V0Addr = Rd32 (MDP_VP_0_VIG_0_BASE + MDP_SSPP_SRC0_ADDR);
  UINT32   V0Str  = Rd32 (MDP_VP_0_VIG_0_BASE + MDP_SSPP_SRC_YSTRIDE0);
  UINT32   V0Fmt  = Rd32 (MDP_VP_0_VIG_0_BASE + MDP_SSPP_SRC_FORMAT);
  UINT32   V0Unp  = Rd32 (MDP_VP_0_VIG_0_BASE + MDP_SSPP_SRC_UNPACK);
  UINT32   V0Op   = Rd32 (MDP_VP_0_VIG_0_BASE + MDP_SSPP_SRC_OP_MODE);
  UINT32   V1Sz   = Rd32 (MDP_VP_0_VIG_1_BASE + MDP_SSPP_SRC_SIZE);
  UINT32   V1Addr = Rd32 (MDP_VP_0_VIG_1_BASE + MDP_SSPP_SRC0_ADDR);
  UINT32   V1Str  = Rd32 (MDP_VP_0_VIG_1_BASE + MDP_SSPP_SRC_YSTRIDE0);
  UINT32   V1Fmt  = Rd32 (MDP_VP_0_VIG_1_BASE + MDP_SSPP_SRC_FORMAT);
  UINT32   V1Unp  = Rd32 (MDP_VP_0_VIG_1_BASE + MDP_SSPP_SRC_UNPACK);
  UINT32   V1Op   = Rd32 (MDP_VP_0_VIG_1_BASE + MDP_SSPP_SRC_OP_MODE);
  BOOLEAN  Healed = FALSE;

  if (VerboseLog) {
    DEBUG ((DEBUG_WARN,
      "S23DisplayFixDxe v4: VIG0 SZ=0x%08X ADDR=0x%08X STR=0x%04X FMT=0x%08X OP=0x%08X | VIG1 ADDR=0x%08X STR=0x%04X FMT=0x%08X\n",
      V0Sz, V0Addr, V0Str, V0Fmt, V0Op, V1Addr, V1Str, V1Fmt));
  }

  if ((V0Sz != 0U) &&
      ((V0Addr != S23_FB_PHYS_ADDR) || (V0Str != S23_FB_STRIDE_BYTES) ||
       (V0Fmt != 0x000237FFU) || (V0Unp != 0x03020001U) || ((V0Op & 1U) != 0U))) {
    Wr32 (MDP_VP_0_VIG_0_BASE + MDP_SSPP_SRC_SIZE,     0x0924021CU);
    Wr32 (MDP_VP_0_VIG_0_BASE + MDP_SSPP_SRC_IMG_SIZE, 0x09240438U);
    Wr32 (MDP_VP_0_VIG_0_BASE + MDP_SSPP_SRC_XY,       0x00000000U);
    Wr32 (MDP_VP_0_VIG_0_BASE + MDP_SSPP_OUT_SIZE,     0x0924021CU);
    Wr32 (MDP_VP_0_VIG_0_BASE + MDP_SSPP_OUT_XY,       0x00000000U);
    Wr32 (MDP_VP_0_VIG_0_BASE + MDP_SSPP_SRC0_ADDR,    S23_FB_PHYS_ADDR);
    Wr32 (MDP_VP_0_VIG_0_BASE + MDP_SSPP_SRC_YSTRIDE0, S23_FB_STRIDE_BYTES);
    Wr32 (MDP_VP_0_VIG_0_BASE + MDP_SSPP_SRC_FORMAT,   0x000237FFU);
    Wr32 (MDP_VP_0_VIG_0_BASE + MDP_SSPP_SRC_UNPACK,   0x03020001U);
    Wr32 (MDP_VP_0_VIG_0_BASE + MDP_SSPP_SRC_OP_MODE,  0x00000000U);
    Healed = TRUE;
  }

  if ((V1Sz != 0U) &&
      ((V1Addr != S23_FB_PHYS_ADDR) || (V1Str != S23_FB_STRIDE_BYTES) ||
       (V1Fmt != 0x000237FFU) || (V1Unp != 0x03020001U) || ((V1Op & 1U) != 0U))) {
    Wr32 (MDP_VP_0_VIG_1_BASE + MDP_SSPP_SRC_SIZE,     0x0924021CU);
    Wr32 (MDP_VP_0_VIG_1_BASE + MDP_SSPP_SRC_IMG_SIZE, 0x09240438U);
    Wr32 (MDP_VP_0_VIG_1_BASE + MDP_SSPP_SRC_XY,       0x0000021CU);
    Wr32 (MDP_VP_0_VIG_1_BASE + MDP_SSPP_OUT_SIZE,     0x0924021CU);
    Wr32 (MDP_VP_0_VIG_1_BASE + MDP_SSPP_OUT_XY,       0x00000000U);
    Wr32 (MDP_VP_0_VIG_1_BASE + MDP_SSPP_SRC0_ADDR,    S23_FB_PHYS_ADDR);
    Wr32 (MDP_VP_0_VIG_1_BASE + MDP_SSPP_SRC_YSTRIDE0, S23_FB_STRIDE_BYTES);
    Wr32 (MDP_VP_0_VIG_1_BASE + MDP_SSPP_SRC_FORMAT,   0x000237FFU);
    Wr32 (MDP_VP_0_VIG_1_BASE + MDP_SSPP_SRC_UNPACK,   0x03020001U);
    Wr32 (MDP_VP_0_VIG_1_BASE + MDP_SSPP_SRC_OP_MODE,  0x00000000U);
    Healed = TRUE;
  }

  if (Healed) {
    Wr32 (MDP_CTL_0_FLUSH, 0x00042005U);
  }
}

STATIC BOOLEAN
IsMdssG116GateOpen (
  VOID
  )
{
  UINT32  CoreBcr;
  UINT32  MdpCbcr;
  UINT32  AhbCbcr;
  UINT32  Gdscr;
  UINT32  CfgGdscr;

  CoreBcr  = Rd32 (DISP_CC_MDSS_CORE_BCR);
  MdpCbcr  = Rd32 (DISP_CC_MDSS_MDP_CLK_CBCR);
  AhbCbcr  = Rd32 (DISP_CC_MDSS_AHB_CLK_CBCR);
  Gdscr    = Rd32 (DISP_CC_MDSS_CORE_GDSCR);
  CfgGdscr = Rd32 (DISP_CC_MDSS_CORE_CFG_GDSCR);

  if ((CoreBcr & 1U) != 0U) {
    return FALSE;
  }
  if ((MdpCbcr & 0x80000001U) != 1U) {
    return FALSE;
  }
  if ((AhbCbcr & 0x80000001U) != 1U) {
    return FALSE;
  }
  if ((Gdscr & 0x80000007U) != 0x80000000U) {
    return FALSE;
  }
  if ((CfgGdscr & 0x00018000U) != 0x00010000U) {
    return FALSE;
  }
  return TRUE;
}

#if S23_ENABLE_DSI_TPG_WAKE
STATIC BOOLEAN
Dsi0WaitIdle (
  VOID
  )
{
  UINT32  I;

  for (I = 0; I < 60U; I++) {
    if ((Rd32 (DSI0_STATUS) & 0x07U) == 0U) {
      return TRUE;
    }
    gBS->Stall ((I < 10U) ? 20U : 1000U);
  }
  return FALSE;
}

STATIC BOOLEAN
Dsi0SendTpgFifoPkt (
  IN CONST UINT32  *Dwords,
  IN UINT32        NumDwords
  )
{
  UINT32   SavedDmaCtrl;
  UINT32   DmaCtrl;
  UINT32   IntCtrl;
  UINT32   FinalInt = 0;
  UINT32   I;
  BOOLEAN  Done = FALSE;

  if (!Dsi0WaitIdle ()) {
    return FALSE;
  }

  SavedDmaCtrl = Rd32 (DSI0_CMD_MODE_DMA_CTRL);

  Wr32 (DSI0_TPG_MAIN_CONTROL, 0U);
  Wr32 (DSI0_TPG_DMA_FIFO_RESET, 1U);
  gBS->Stall (2);
  Wr32 (DSI0_TPG_DMA_FIFO_RESET, 0U);

  Wr32 (DSI0_TPG_MAIN_CONTROL, (1U << 1) | (1U << 2) | (3U << 16));

  for (I = 0; I < NumDwords; I++) {
    Wr32 (DSI0_TPG_DMA_FIFO_DATA, Dwords[I]);
  }
  if ((NumDwords & 1U) != 0U) {
    Wr32 (DSI0_TPG_DMA_FIFO_DATA, 0U);
  }

  DmaCtrl  = SavedDmaCtrl;
  DmaCtrl &= ~((1U << 31) | (1U << 30) | (1U << 29) | (1U << 24));
  DmaCtrl |= (1U << 28) | (1U << 26);
  Wr32 (DSI0_CMD_MODE_DMA_CTRL, DmaCtrl);

  IntCtrl = Rd32 (DSI0_INT_CTRL);
  Wr32 (DSI0_INT_CTRL, (IntCtrl & 0xAAEEAAFEU) | 1U);

  Wr32 (DSI0_DMA_CMD_LENGTH, NumDwords * 4U);
  Wr32 (DSI0_CMD_MODE_DMA_SW_TRIGGER, 1U);

  for (I = 0; I < 75U; I++) {
    FinalInt = Rd32 (DSI0_INT_CTRL);
    if ((FinalInt & 1U) != 0U) {
      Wr32 (DSI0_INT_CTRL, (FinalInt & 0xAAEEAAFEU) | 1U);
      Done = TRUE;
      break;
    }
    gBS->Stall ((I < 25U) ? 20U : 1000U);
  }

  Wr32 (DSI0_TPG_MAIN_CONTROL, 0U);
  Wr32 (DSI0_TPG_DMA_FIFO_RESET, 1U);
  gBS->Stall (2);
  Wr32 (DSI0_TPG_DMA_FIFO_RESET, 0U);
  Wr32 (DSI0_CMD_MODE_DMA_CTRL, SavedDmaCtrl);
  return Done;
}

STATIC BOOLEAN
Dsi0ReadDcsShortBta (
  IN  UINT8   Reg,
  IN  UINT32  MaxRet,
  OUT UINT32  *D0Out
  )
{
  UINT32   SetMax[1];
  UINT32   SavedDmaCtrl;
  UINT32   DmaCtrl;
  UINT32   IntCtrl;
  UINT32   FinalInt = 0;
  UINT32   RdbkCtrl;
  UINT32   I;
  BOOLEAN  Done = FALSE;

  if (D0Out != NULL) {
    *D0Out = 0;
  }
  if (!Dsi0WaitIdle ()) {
    return FALSE;
  }

  Wr32 (DSI0_RDBK_DATA_CTRL, 1U);
  gBS->Stall (5);
  Wr32 (DSI0_RDBK_DATA_CTRL, 0U);
  gBS->Stall (5);

  SetMax[0] = 0x80370000U | (MaxRet & 0xFFFFU);
  if (!Dsi0SendTpgFifoPkt (SetMax, 1)) {
    return FALSE;
  }

  SavedDmaCtrl = Rd32 (DSI0_CMD_MODE_DMA_CTRL);
  Wr32 (DSI0_TPG_MAIN_CONTROL, 0U);
  Wr32 (DSI0_TPG_DMA_FIFO_RESET, 1U);
  gBS->Stall (2);
  Wr32 (DSI0_TPG_DMA_FIFO_RESET, 0U);
  Wr32 (DSI0_TPG_MAIN_CONTROL, (1U << 1) | (1U << 2) | (3U << 16));
  Wr32 (DSI0_TPG_DMA_FIFO_DATA, 0xA0060000U | (UINT32)Reg);
  Wr32 (DSI0_TPG_DMA_FIFO_DATA, 0U);

  DmaCtrl  = SavedDmaCtrl;
  DmaCtrl &= ~((1U << 31) | (1U << 30) | (1U << 29) | (1U << 24));
  DmaCtrl |= (1U << 28) | (1U << 26);
  Wr32 (DSI0_CMD_MODE_DMA_CTRL, DmaCtrl);

  IntCtrl = Rd32 (DSI0_INT_CTRL);
  Wr32 (DSI0_INT_CTRL, (IntCtrl & 0xAAEEAAFEU) | 1U | (1U << 20));
  Wr32 (DSI0_DMA_CMD_LENGTH, 4U);
  Wr32 (DSI0_CMD_MODE_DMA_SW_TRIGGER, 1U);

  for (I = 0; I < 100U; I++) {
    FinalInt = Rd32 (DSI0_INT_CTRL);
    if (((FinalInt & 1U) != 0U) && ((FinalInt & (1U << 20)) != 0U)) {
      Done = TRUE;
      break;
    }
    DelayMs (1);
  }
  Wr32 (DSI0_INT_CTRL, (FinalInt & 0xAAEEAAFEU) | 1U | (1U << 20));

  RdbkCtrl = Rd32 (DSI0_RDBK_DATA_CTRL);
  if (Done && ((RdbkCtrl >> 16) >= 4U) && (D0Out != NULL)) {
    *D0Out = Rd32 (DSI0_RDBK_DATA0);
  } else {
    Done = FALSE;
  }

  Wr32 (DSI0_TPG_MAIN_CONTROL, 0U);
  Wr32 (DSI0_TPG_DMA_FIFO_RESET, 1U);
  gBS->Stall (2);
  Wr32 (DSI0_TPG_DMA_FIFO_RESET, 0U);
  Wr32 (DSI0_CMD_MODE_DMA_CTRL, SavedDmaCtrl);
  return Done;
}

STATIC VOID
TryDsi0S6e3facWakeFallback (
  IN BOOLEAN  SendSleepOut
  )
{
  STATIC CONST UINT32  PktUnlock9f[2] = { 0xC0390003U, 0xFFA5A59FU }; /* 9F A5 A5 */
  STATIC CONST UINT32  PktUnlockF0[2] = { 0xC0390003U, 0xFF5A5AF0U }; /* F0 5A 5A */
  STATIC CONST UINT32  PktUnlockF1[2] = { 0xC0390003U, 0xFF5A5AF1U }; /* F1 5A 5A */
  STATIC CONST UINT32  PktUnlockFc[2] = { 0xC0390003U, 0xFF5A5AFCU }; /* FC 5A 5A */
  STATIC CONST UINT32  PktDscEn[1]    = { 0x80070001U };              /* DT=0x07 DSC Enable (0x01) */
  STATIC CONST UINT32  PktSlpOut[1]   = { 0x80050011U };              /* 11 (Sleep Out) */
  STATIC CONST UINT32  PktCaset[3]    = { 0xC0390005U, 0x0400002AU, 0xFFFFFF37U }; /* 2A 00 00 04 37 */
  STATIC CONST UINT32  PktPaset[3]    = { 0xC0390005U, 0x0900002BU, 0xFFFFFF23U }; /* 2B 00 00 09 23 */
  STATIC CONST UINT32  PktTeOn[1]     = { 0x80150035U };              /* 35 00 (TE ON) */
  STATIC CONST UINT32  PktWrCtrld[1]  = { 0x80152853U };              /* 53 28 (BCTRL|BL on) */
  STATIC CONST UINT32  PktDbvMax[2]   = { 0xC0390003U, 0xFFFF0751U }; /* 51 07 FF */
  STATIC CONST UINT32  PktLatchF7[1]  = { 0x80150FF7U };              /* F7 0F (update latch) */
  STATIC CONST UINT32  PktDispOn[1]   = { 0x80050029U };              /* 29 (Display On) */
  STATIC CONST UINT32  PktLockFc[2]   = { 0xC0390003U, 0xFFA5A5FCU }; /* FC A5 A5 */
  STATIC CONST UINT32  PktLockF1[2]   = { 0xC0390003U, 0xFFA5A5F1U }; /* F1 A5 A5 */
  STATIC CONST UINT32  PktLockF0[2]   = { 0xC0390003U, 0xFFA5A5F0U }; /* F0 A5 A5 */
  STATIC CONST UINT32  PktLock9f[2]   = { 0xC0390003U, 0xFF5A5A9FU }; /* 9F 5A 5A */

  UINT32  EscCbcr = Rd32 (DISP_CC_MDSS_ESC0_CLK_CBCR);
  UINT32  DsiCtrl = Rd32 (DSI0_CTRL);
  UINT32  PrevAr;

  if ((EscCbcr & 0x80000001U) != 1U || (DsiCtrl & 0x05U) != 0x05U) {
    return;
  }

  PrevAr = Rd32 (MDP_INTF_1_AUTOREFRESH_CONFIG);
  if ((PrevAr & 0x80000000U) != 0U) {
    Wr32 (MDP_INTF_1_AUTOREFRESH_CONFIG, PrevAr & ~0x80000000U);
    DelayMs (20);
  }

  DEBUG ((DEBUG_WARN, "S23DisplayFixDxe v4: Running DSI0 TPG-FIFO S6E3FAC wake (SlpOut=%u)\n", SendSleepOut ? 1U : 0U));

  (VOID)Dsi0SendTpgFifoPkt (PktUnlock9f, 2);
  (VOID)Dsi0SendTpgFifoPkt (PktUnlockF0, 2);
  (VOID)Dsi0SendTpgFifoPkt (PktUnlockF1, 2);
  (VOID)Dsi0SendTpgFifoPkt (PktUnlockFc, 2);
  (VOID)Dsi0SendTpgFifoPkt (PktDscEn,    1);
  if (SendSleepOut) {
    (VOID)Dsi0SendTpgFifoPkt (PktSlpOut, 1);
    DelayMs (120);
  }
  (VOID)Dsi0SendTpgFifoPkt (PktCaset,   3);
  (VOID)Dsi0SendTpgFifoPkt (PktPaset,   3);
  (VOID)Dsi0SendTpgFifoPkt (PktTeOn,    1);
  (VOID)Dsi0SendTpgFifoPkt (PktWrCtrld, 1);
  (VOID)Dsi0SendTpgFifoPkt (PktDbvMax,  2);
  (VOID)Dsi0SendTpgFifoPkt (PktLatchF7, 1);
  (VOID)Dsi0SendTpgFifoPkt (PktDispOn,  1);
  DelayMs (20);
  (VOID)Dsi0SendTpgFifoPkt (PktLockFc,  2);
  (VOID)Dsi0SendTpgFifoPkt (PktLockF1,  2);
  (VOID)Dsi0SendTpgFifoPkt (PktLockF0,  2);
  (VOID)Dsi0SendTpgFifoPkt (PktLock9f,  2);

  Wr32 (MDP_INTF_1_TEAR_CHECK_EN, 1U);
  Wr32 (MDP_INTF_1_AUTOREFRESH_CONFIG, AUTOREFRESH_ENABLE_60HZ);
  Wr32 (MDP_CTL_0_START, 1U);
}
#endif

STATIC VOID
MonitorAndHealRefresh (
  IN BOOLEAN  IsExitBootServices
  )
{
  UINT32   HwVer;
  UINT32   DsiCtrl;
  UINT32   SyncVsync;
  UINT32   FlcEn;
  UINT32   FrameCnt;
  UINT32   TearEn;
  UINT32   TeIntCnt;
  UINT32   AutoRef;
  UINT32   ArStatus;
  BOOLEAN  ArArmed;
  BOOLEAN  Ticked = FALSE;
  BOOLEAN  NeedKick = FALSE;

  EnsureAppsSmmuMdpIdentityPassThrough (FALSE);

  if (!IsMdssG116GateOpen ()) {
    return;
  }

  HwVer = Rd32 (MDSS_HW_VERSION);
  if ((HwVer == 0U) || (HwVer == 0xFFFFFFFFU)) {
    return;
  }

  DsiCtrl   = Rd32 (DSI0_CTRL);
  SyncVsync = Rd32 (MDP_INTF_1_SYNC_VSYNC);
  if (((DsiCtrl & 0x05U) != 0x05U) || ((SyncVsync & (1U << 19)) == 0U)) {
    return;
  }

  VerifyAndHealMdpVigPipes (FALSE);

  FlcEn    = Rd32 (MDP_INTF_1_FLC_EN);
  (VOID)FlcEn;
  FrameCnt = Rd32 (MDP_INTF_1_FRAME_COUNT);
  TearEn   = Rd32 (MDP_INTF_1_TEAR_CHECK_EN);
  TeIntCnt = Rd32 (MDP_INTF_1_TEAR_INT_COUNT);
  AutoRef  = Rd32 (MDP_INTF_1_AUTOREFRESH_CONFIG);
  ArStatus = Rd32 (MDP_INTF_1_AUTOREFRESH_STATUS);

  ArArmed = ((TearEn & 1U) != 0U) && ((AutoRef & 0x80000000U) != 0U);

  if (mHaveSample) {
    if ((ArStatus != mLastArStatus) || (TeIntCnt != mLastTeIntCnt) ||
        (FrameCnt != mLastFrameCount)) {
      Ticked = TRUE;
      mObservedTicking = TRUE;
      mStallStreak = 0;
    } else if (ArArmed) {
      mStallStreak++;
    }
  }

  if (!ArArmed) {
    NeedKick = TRUE;
  } else if (IsExitBootServices) {
    if (!mObservedTicking || (mStallStreak >= 2U)) {
      NeedKick = TRUE;
    }
  } else if (mHaveSample && !Ticked && (mStallStreak >= 2U)) {
    NeedKick = TRUE;
  }

  if (NeedKick) {
    Wr32 (MDP_INTF_1_TEAR_CHECK_EN, 1U);
    Wr32 (MDP_INTF_1_AUTOREFRESH_CONFIG, AUTOREFRESH_ENABLE_60HZ);
    Wr32 (MDP_CTL_0_START, 1U);
    mStallStreak = 0;
  }

  mLastFrameCount = FrameCnt;
  mLastTeIntCnt   = TeIntCnt;
  mLastArStatus   = ArStatus;
  mHaveSample     = TRUE;
}

STATIC VOID
EFIAPI
OnRefreshTimer (
  IN EFI_EVENT  Event,
  IN VOID       *Context
  )
{
  (VOID)Event;
  (VOID)Context;
  MonitorAndHealRefresh (FALSE);
}

STATIC VOID
EFIAPI
OnExitBootServices (
  IN EFI_EVENT  Event,
  IN VOID       *Context
  )
{
  (VOID)Event;
  (VOID)Context;

  if (mRefreshTimer != NULL) {
    gBS->SetTimer (mRefreshTimer, TimerCancel, 0);
  }

  MonitorAndHealRefresh (TRUE);
}

EFI_STATUS
EFIAPI
S23DisplayFixEntryPoint (
  IN EFI_HANDLE        ImageHandle,
  IN EFI_SYSTEM_TABLE  *SystemTable
  )
{
  EFI_STATUS  Status;

  (VOID)ImageHandle;
  (VOID)SystemTable;

  EnsureAppsSmmuMdpIdentityPassThrough (TRUE);

  if (IsMdssG116GateOpen ()) {
    UINT32  HwVer   = Rd32 (MDSS_HW_VERSION);
    UINT32  DsiCtrl = Rd32 (DSI0_CTRL);
    UINT32  DscCmd  = Rd32 (DSI0_CMD_COMPRESSION_MODE_CTRL);
    UINT32  SyncVs  = Rd32 (MDP_INTF_1_SYNC_VSYNC);
    UINT32  UrCnt   = Rd32 (MDP_INTF_1_UNDERRUN_COUNT);
    UINT32  Fc1;
    UINT32  Te1;
    UINT32  ArSt1;
    UINT32  Fc2;
    UINT32  Te2;
    UINT32  ArSt2;

    DEBUG ((DEBUG_WARN,
      "S23DisplayFixDxe v4: G116Gate OPEN (HW=0x%08X DSI0=0x%08X DSC_CMD=0x%08X SYNC=0x%08X UR=0x%08X)\n",
      HwVer, DsiCtrl, DscCmd, SyncVs, UrCnt));

    VerifyAndHealMdpVigPipes (TRUE);

    if (((DsiCtrl & 0x05U) == 0x05U) && ((SyncVs & (1U << 19)) != 0U)) {
      UINT32  TearEn  = Rd32 (MDP_INTF_1_TEAR_CHECK_EN);
      UINT32  AutoRef = Rd32 (MDP_INTF_1_AUTOREFRESH_CONFIG);
      if (((TearEn & 1U) == 0U) || ((AutoRef & 0x80000000U) == 0U)) {
        Wr32 (MDP_INTF_1_TEAR_CHECK_EN, 1U);
        Wr32 (MDP_INTF_1_AUTOREFRESH_CONFIG, AUTOREFRESH_ENABLE_60HZ);
        Wr32 (MDP_CTL_0_START, 1U);
      }
    }

    Fc1   = Rd32 (MDP_INTF_1_FRAME_COUNT);
    Te1   = Rd32 (MDP_INTF_1_TEAR_INT_COUNT);
    ArSt1 = Rd32 (MDP_INTF_1_AUTOREFRESH_STATUS);

    DelayMs (35);
    Fc2   = Rd32 (MDP_INTF_1_FRAME_COUNT);
    Te2   = Rd32 (MDP_INTF_1_TEAR_INT_COUNT);
    ArSt2 = Rd32 (MDP_INTF_1_AUTOREFRESH_STATUS);

    if ((Fc2 != Fc1) || (ArSt2 != ArSt1) || (Te2 != Te1)) {
      mObservedTicking = TRUE;
    }

    DEBUG ((DEBUG_WARN,
      "S23DisplayFixDxe v4: 35ms delta FC=0x%08X->0x%08X TE=0x%08X->0x%08X AR_ST=%u->%u\n",
      Fc1, Fc2, Te1, Te2, ArSt1, ArSt2));

#if S23_ENABLE_DSI_TPG_WAKE
    if (((Rd32 (DISP_CC_MDSS_ESC0_CLK_CBCR) & 0x80000001U) == 1U) &&
        ((DsiCtrl & 0x05U) == 0x05U) && ((SyncVs & (1U << 19)) != 0U)) {
      UINT32   PrevAr   = Rd32 (MDP_INTF_1_AUTOREFRESH_CONFIG);
      UINT32   D0Id     = 0;
      UINT32   D0Pwr    = 0;
      UINT32   D0Dbv    = 0;
      BOOLEAN  OkId;
      BOOLEAN  OkPwr;
      BOOLEAN  OkDbv;
      BOOLEAN  NeedWake = FALSE;
      BOOLEAN  NeedSlp  = FALSE;

      if ((PrevAr & 0x80000000U) != 0U) {
        Wr32 (MDP_INTF_1_AUTOREFRESH_CONFIG, PrevAr & ~0x80000000U);
        DelayMs (20);
      }

      OkId  = Dsi0ReadDcsShortBta (0x04U, 4U, &D0Id);
      OkPwr = Dsi0ReadDcsShortBta (0x0AU, 2U, &D0Pwr);
      OkDbv = Dsi0ReadDcsShortBta (0x52U, 2U, &D0Dbv);

      if ((PrevAr & 0x80000000U) != 0U) {
        Wr32 (MDP_INTF_1_AUTOREFRESH_CONFIG, PrevAr);
      }

      if (OkPwr && OkDbv) {
        UINT8   Pwr = (UINT8)((D0Pwr >> 16) & 0xFFU);
        UINT16  Dbv = (UINT16)((D0Dbv >> 8) & 0xFFFFU);
        if (((Pwr & 0x14U) != 0x14U) || (Dbv <= 0x0010U) ||
            ((Fc2 == Fc1) && (Te2 == Te1))) {
          NeedWake = TRUE;
          NeedSlp  = ((Pwr & 0x10U) == 0U) || ((Fc2 == Fc1) && (Te2 == Te1));
        }
        DEBUG ((DEBUG_WARN,
          "S23DisplayFixDxe v4: BTA RDDID=0x%08X(ok=%u) Pwr=0x%02X Dbv=0x%04X NeedWake=%u Slp=%u\n",
          D0Id, OkId ? 1U : 0U, Pwr, Dbv, NeedWake ? 1U : 0U, NeedSlp ? 1U : 0U));
      } else if ((Fc2 == Fc1) && (Te2 == Te1)) {
        NeedWake = TRUE;
        NeedSlp  = TRUE;
        DEBUG ((DEBUG_WARN, "S23DisplayFixDxe v4: BTA read failed & frame/TE stalled -> forcing wake\n"));
      }

      if (NeedWake) {
        TryDsi0S6e3facWakeFallback (NeedSlp);
      }
    }
#endif

    mLastFrameCount = Rd32 (MDP_INTF_1_FRAME_COUNT);
    mLastTeIntCnt   = Rd32 (MDP_INTF_1_TEAR_INT_COUNT);
    mLastArStatus   = Rd32 (MDP_INTF_1_AUTOREFRESH_STATUS);
    mHaveSample     = TRUE;

    MonitorAndHealRefresh (FALSE);
  } else {
    DEBUG ((DEBUG_WARN, "S23DisplayFixDxe v4: 5-register G116Gate CLOSED at DXE entry; skipping MMIO\n"));
  }

  Status = gBS->CreateEvent (
                  EVT_TIMER | EVT_NOTIFY_SIGNAL,
                  TPL_CALLBACK,
                  OnRefreshTimer,
                  NULL,
                  &mRefreshTimer
                  );
  if (!EFI_ERROR (Status)) {
    gBS->SetTimer (mRefreshTimer, TimerPeriodic, 1000000ULL);
  }

  Status = gBS->CreateEventEx (
                  EVT_NOTIFY_SIGNAL,
                  TPL_NOTIFY,
                  OnExitBootServices,
                  NULL,
                  &gEfiEventExitBootServicesGuid,
                  &mExitBootEvent
                  );
  if (EFI_ERROR (Status)) {
    DEBUG ((DEBUG_WARN, "S23DisplayFixDxe v4: CreateEventEx(ExitBootServices) failed: %r\n", Status));
  }

  return EFI_SUCCESS;
}
