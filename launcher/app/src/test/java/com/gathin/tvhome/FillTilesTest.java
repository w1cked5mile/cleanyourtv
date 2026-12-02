package com.gathin.tvhome;

import org.junit.Test;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertTrue;

/** fill_tiles: tiles grow past the 180dp design size to fill their column and the height, the names with them. */
public class FillTilesTest {

    private static final float D = 2f;              // 1080p TV: 2 px per dp
    private static final int INNER = 1696;          // grid width minus padding at 1920 px (as TileFitTest)
    private static final int GRID_H = 846;          // grid height under the top bar
    private static final int DESIGN_W = Math.round(AppAdapter.DESIGN_W_DP * D);

    @Test
    public void offKeepsTheDesignCap() {
        assertEquals(DESIGN_W, AppAdapter.tileWidthPx(INNER, 3, false, D));
        assertEquals(DESIGN_W, AppAdapter.tileWidthPx(INNER, GRID_H, 3, 1, true, false, false, D));
        assertEquals(1f, AppAdapter.nameScale(400, false, D), 0f);
        int tileH = AppAdapter.tileHeightPx(DESIGN_W);
        assertEquals(AppAdapter.itemHeightPx(tileH, D), AppAdapter.itemHeightPx(tileH, true, false, D));
    }

    @Test
    public void threeColumnsGrowToTheirCell() {
        int w = AppAdapter.tileWidthPx(INNER, 3, true, D);
        assertTrue(w + " <= " + DESIGN_W, w > DESIGN_W);
        assertTrue("the zoomed tile overflows its column", w * AppAdapter.FOCUS_SCALE <= INNER / 3f);
    }

    @Test
    public void plainGridTwoRowsFitTheHeightWithTheirLargerNames() {
        // dock_row false, rows_below_dock 1, three columns: six large tiles in two rows.
        int w = AppAdapter.tileWidthPx(INNER, GRID_H, 3, 1, true, false, true, D);
        assertTrue(w > DESIGN_W);
        int tileH = AppAdapter.tileHeightPx(w);
        assertTrue(AppAdapter.nameScale(tileH, true, D) > 1f);
        int itemH = AppAdapter.itemHeightPx(tileH, false, true, D);
        int needed = itemH * 2 + Math.round((AppAdapter.TOP_ROOM_DP + AppAdapter.COMPACT_BOTTOM_ROOM_DP) * D);
        assertTrue(needed + " > " + GRID_H, needed <= GRID_H + 2);
    }

    @Test
    public void dockAndItsTitleStillFitTheHeight() {
        for (int rows = 0; rows <= 2; rows++) {
            int w = AppAdapter.tileWidthPx(INNER, GRID_H, 3, rows, true, true, true, D);
            int itemH = AppAdapter.itemHeightPx(AppAdapter.tileHeightPx(w), true, true, D);
            int needed = itemH * (rows + 1) + Math.round((AppAdapter.DOCK_EXTRA_DP + AppAdapter.BOTTOM_ROOM_DP
                    + AppAdapter.TITLE_ROOM_DP) * D);
            assertTrue("rows " + rows + ": " + needed + " > " + GRID_H, needed <= GRID_H + 2);
        }
    }

    @Test
    public void narrowColumnsShrinkAsBefore() {
        // From 5 columns a cell is narrower than the design size: fill_tiles changes nothing there.
        int w = AppAdapter.tileWidthPx(INNER, 6, true, D);
        assertEquals(AppAdapter.tileWidthPx(INNER, 6, false, D), w);
        assertEquals(1f, AppAdapter.nameScale(AppAdapter.tileHeightPx(w), true, D), 0f);
    }
}
