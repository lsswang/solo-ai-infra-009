/*
 * cov.c —— 织物试印批次的原生覆盖点数内核（C11，单线程）
 *
 * 领域语义：
 *   每张布(fabric)的每道色层(layer)由若干整数扫描线 y 上的
 *   左闭右开墨段 [x0, x1) 表示；整数列覆盖点数恰为 x1 - x0。
 *   同一条扫描线上、同一布内的所有墨段（跨色层或同层嵌套/重合/接边）
 *   先做区间并集，每个被覆盖的整数点只计一次耗材。
 *
 * 接边修正：[0,5) 与 [5,12) 在半开语义下并集为 [0,12)，长度 12，
 *   不会像闭区间那样多出一个点；合并条件使用 a <= cur_end（端点相接即合并）。
 *
 * 坐标一律 int64：接近 32 位边界的坐标（如 -2147483648 / 2147483647）
 *   其段长可达 2^32-1，绝不能用 int32 求差。
 *
 * ABI 为“列 + 有符号字节步长”，调用方可以传入：
 *   - 紧凑连续数组（stride = 元素字节宽）；
 *   - 带空洞的非连续/间隔视图（stride > 元素字节宽）；
 *   - 负步长反向视图（base 指向最后一个逻辑元素，stride 为负）。
 * 内核内部把逻辑记录按步长 gather 进连续数组后排序，因此进入视图的
 *   物理顺序不影响结果；输出槽位严格按输入的 fabric/layer 索引归位，
 *   保持原布序与色层来源。
 */
#include <stdint.h>
#include <stddef.h>
#include <stdlib.h>
#include <string.h>

#define COV_OK     0
#define COV_E_ARG  (-1)
#define COV_E_NOMEM (-2)

typedef struct {
    int64_t y;
    int64_t x0;
    int64_t x1;
    int32_t fabric;   /* 原始批次中的布序号（输出槽位） */
    int32_t layer;    /* 布内色层序号（输出槽位） */
} cov_row_t;

/* 排序键：(fabric, y, x0, x1, layer)。
 * 同一 (fabric,y) 的区间按左端点排序，便于一趟扫描同时求
 * “布合计（跨层并集）”与“每层并集”。 */
static int cmp_rows(const void *pa, const void *pb) {
    const cov_row_t *a = (const cov_row_t *)pa;
    const cov_row_t *b = (const cov_row_t *)pb;
    if (a->fabric != b->fabric) return a->fabric < b->fabric ? -1 : 1;
    if (a->y != b->y)             return a->y < b->y ? -1 : 1;
    if (a->x0 != b->x0)           return a->x0 < b->x0 ? -1 : 1;
    if (a->x1 != b->x1)           return a->x1 < b->x1 ? -1 : 1;
    if (a->layer != b->layer)     return a->layer < b->layer ? -1 : 1;
    return 0;
}

static inline int64_t load_i64(const void *base, int64_t stride, size_t i) {
    return *(const int64_t *)((const char *)base + (int64_t)i * stride);
}

static inline int32_t load_i32(const void *base, int64_t stride, size_t i) {
    return *(const int32_t *)((const char *)base + (int64_t)i * stride);
}

/*
 * cov_compute_cols —— 计算整批覆盖点数。
 *
 * 参数:
 *   y,x0,x1 : int64 列基址；对应 *_stride 为相邻逻辑元素的字节步长（可负）
 *   fi,li   : int32 布/层索引列基址与步长
 *   n       : 逻辑墨段条数
 *   n_fab   : 布输出槽位数（批次原序）
 *   n_lay   : 每布色层容量（lay_out 的行宽）
 *   fab_out : int64[n_fab]，每布全部色层合计覆盖点
 *   lay_out : int64[n_fab*n_lay]，第 f 布第 l 层 -> lay_out[f*n_lay+l]
 *
 * 返回 COV_OK；参数非法或内存不足返回负错误码。成功时输出数组被清零后填充。
 * 调用方（Python 校验层）负责拒绝无法形成有效墨段的布，故此处的
 * x0 >= x1 / 索引越界仅为防御性护栏。
 */
int cov_compute_cols(const void *y,  int64_t y_stride,
                     const void *x0, int64_t x0_stride,
                     const void *x1, int64_t x1_stride,
                     const void *fi, int64_t fi_stride,
                     const void *li, int64_t li_stride,
                     size_t n, int32_t n_fab, int32_t n_lay,
                     int64_t *fab_out, int64_t *lay_out) {
    if (n_fab <= 0 || n_lay <= 0 || fab_out == NULL || lay_out == NULL)
        return COV_E_ARG;
    if (n > 0 && (y == NULL || x0 == NULL || x1 == NULL ||
                  fi == NULL || li == NULL))
        return COV_E_ARG;

    memset(fab_out, 0, (size_t)n_fab * sizeof(int64_t));
    memset(lay_out, 0, (size_t)n_fab * (size_t)n_lay * sizeof(int64_t));
    if (n == 0)
        return COV_OK;

    /* 按任意步长 gather 成连续记录；这是内核唯一的大块堆分配。 */
    cov_row_t *rows = (cov_row_t *)malloc(n * sizeof(cov_row_t));
    if (rows == NULL)
        return COV_E_NOMEM;

    for (size_t i = 0; i < n; ++i) {
        rows[i].y      = load_i64(y,  y_stride,  i);
        rows[i].x0     = load_i64(x0, x0_stride, i);
        rows[i].x1     = load_i64(x1, x1_stride, i);
        rows[i].fabric = load_i32(fi, fi_stride, i);
        rows[i].layer  = load_i32(li, li_stride, i);
        if (rows[i].fabric < 0 || rows[i].fabric >= n_fab ||
            rows[i].layer < 0 || rows[i].layer >= n_lay ||
            rows[i].x0 >= rows[i].x1) {
            free(rows);
            return COV_E_ARG;
        }
    }

    qsort(rows, n, sizeof(cov_row_t), cmp_rows);

    /* 每条扫描线组内，为每个色层维护一个标量并集合并状态。 */
    int64_t *ls = (int64_t *)calloc((size_t)n_lay, sizeof(int64_t));
    int64_t *le = (int64_t *)calloc((size_t)n_lay, sizeof(int64_t));
    unsigned char *lh = (unsigned char *)calloc((size_t)n_lay, 1);
    if (ls == NULL || le == NULL || lh == NULL) {
        free(ls); free(le); free(lh); free(rows);
        return COV_E_NOMEM;
    }

    size_t i = 0;
    while (i < n) {
        const int32_t f = rows[i].fabric;
        const int64_t yv = rows[i].y;

        /* 布级（跨层）并集合并器，初值取组内排序后的第一条。 */
        int64_t fs = rows[i].x0;
        int64_t fe = rows[i].x1;

        size_t j = i;
        while (j < n && rows[j].fabric == f && rows[j].y == yv) {
            const cov_row_t *r = &rows[j];

            /* —— 布合计：同一 (f,y) 上所有色层区间的并集 —— */
            if (r->x0 <= fe) {
                if (r->x1 > fe) fe = r->x1;   /* 相交或端点相接：扩展 */
            } else {
                fab_out[f] += fe - fs;        /* 左闭右开：长度即点数 */
                fs = r->x0;
                fe = r->x1;
            }

            /* —— 色层合计：同层子序列因全局按 x0 排序而保持 x0 有序 —— */
            const int32_t l = r->layer;
            if (!lh[l]) {
                lh[l] = 1;
                ls[l] = r->x0;
                le[l] = r->x1;
            } else if (r->x0 <= le[l]) {
                if (r->x1 > le[l]) le[l] = r->x1;
            } else {
                lay_out[(size_t)f * (size_t)n_lay + l] += le[l] - ls[l];
                ls[l] = r->x0;
                le[l] = r->x1;
            }
            ++j;
        }

        fab_out[f] += fe - fs;
        for (int32_t l = 0; l < n_lay; ++l) {
            if (lh[l]) {
                lay_out[(size_t)f * (size_t)n_lay + l] += le[l] - ls[l];
                lh[l] = 0;   /* 下一条扫描线重新开始，杜绝跨行/跨布残留 */
            }
        }
        i = j;
    }

    free(lh);
    free(le);
    free(ls);
    free(rows);
    return COV_OK;
}
