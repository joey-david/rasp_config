// Per-frame odometry and edge-safety flow for the robot, in C++.
//
// This ports perception/odometry/{heading,looming,angular,linear}.py and
// hardware/safety/danger.py:band_rates, which stay as the reference and give
// the same answers on recorded drives. Gains over Python: each frame's image
// pyramid is built once and shared by every Lucas-Kanade call (the Python
// binding cannot pass pyramids), and the small fits run without numpy's
// per-call overhead.
//
// Exposed through a plain C ABI for ctypes (perception/odometry/native.py).
#include <opencv2/core.hpp>
#include <opencv2/imgproc.hpp>
#include <opencv2/video/tracking.hpp>

#include <algorithm>
#include <cmath>
#include <vector>

namespace {

const cv::Size kWin(11, 11);
const int kLevels = 2;
const cv::TermCriteria kOdoCriteria(cv::TermCriteria::EPS | cv::TermCriteria::COUNT, 20, 0.03);
const cv::TermCriteria kSafetyCriteria(cv::TermCriteria::EPS | cv::TermCriteria::COUNT, 30, 0.01);  // OpenCV's default, as danger.py uses

double median(std::vector<double> v) {
    if (v.empty()) return 0.0;
    size_t n = v.size(), k = n / 2;
    std::nth_element(v.begin(), v.begin() + k, v.end());
    double hi = v[k];
    if (n % 2) return hi;
    return 0.5 * (hi + *std::max_element(v.begin(), v.begin() + k));
}

// Nearest-rank quantile, as the Python quantile() helpers.
double quantile(std::vector<double> v, double q) {
    size_t k = std::min(v.size() - 1, static_cast<size_t>(q * v.size()));
    std::nth_element(v.begin(), v.begin() + k, v.end());
    return v[k];
}

// Least squares y = c0 + c1 * x.
void fit_line(const std::vector<double>& x, const std::vector<double>& y, double& c0, double& c1) {
    double n = x.size(), sx = 0, sy = 0, sxx = 0, sxy = 0;
    for (size_t i = 0; i < x.size(); ++i) { sx += x[i]; sy += y[i]; sxx += x[i] * x[i]; sxy += x[i] * y[i]; }
    double den = n * sxx - sx * sx;
    c1 = std::abs(den) > 1e-12 ? (n * sxy - sx * sy) / den : 0.0;
    c0 = (sy - c1 * sx) / n;
}

// The fit, then a refit without points whose residual is past 2.5x the median.
void robust_fit(const std::vector<double>& x, const std::vector<double>& y, double& c0, double& c1) {
    fit_line(x, y, c0, c1);
    std::vector<double> res(x.size());
    for (size_t i = 0; i < x.size(); ++i) res[i] = std::abs(y[i] - (c0 + c1 * x[i]));
    double cut = 2.5 * quantile(res, 0.5) + 1e-6;
    std::vector<double> kx, ky;
    for (size_t i = 0; i < x.size(); ++i)
        if (res[i] <= cut) { kx.push_back(x[i]); ky.push_back(y[i]); }
    fit_line(kx, ky, c0, c1);
}

// Corners in rows [y0, y1), searched under a mask on the whole image as the
// Python versions do. Searching only those rows is cheaper but picks
// different corners near the band edges, which moved edge-safety rates on
// recorded drives; the thresholds were tuned on the masked search.
std::vector<cv::Point2f> corners_in_rows(const cv::Mat& img, int y0, int y1, int count, double min_dist) {
    std::vector<cv::Point2f> pts;
    cv::Mat mask = cv::Mat::zeros(img.size(), CV_8U);
    mask.rowRange(y0, y1).setTo(255);
    cv::goodFeaturesToTrack(img, pts, count, 0.01, min_dist, mask, 5);
    return pts;
}

void track(const std::vector<cv::Mat>& a, const std::vector<cv::Mat>& b, const std::vector<cv::Point2f>& p0,
           std::vector<cv::Point2f>& p1, std::vector<uchar>& ok, const cv::TermCriteria& crit) {
    std::vector<float> err;
    p1.clear(); ok.clear();
    if (!p0.empty()) cv::calcOpticalFlowPyrLK(a, b, p0, p1, ok, err, kWin, kLevels, crit);
}

std::vector<cv::Mat> pyramid(const cv::Mat& img) {
    std::vector<cv::Mat> pyr;
    cv::buildOpticalFlowPyramid(img, pyr, kWin, kLevels);
    return pyr;
}

}  // namespace

extern "C" {

struct Odometry {
    int ready;              // 0 on the first frame after a reset
    double heading, heading_rate;
    int heading_points, heading_fresh;
    double ttc[3];
    int ttc_fresh;
    double dx, angular_score, dy, linear_score, dt;
};

struct Tracker {
    double fx_px;
    cv::Mat prev;
    std::vector<cv::Mat> prev_pyr;
    double prev_t = 0;
    // Heading (heading.py)
    double heading = 0, base = 0;
    std::vector<cv::Point2f> key_pts, pts;
    // Looming (looming.py): smoothed 1/TTC per sector
    bool has_inverse = false;
    double inverse[3] = {0, 0, 0};
    // Phase correlation bands of the previous frame
    cv::Mat prev_ang, prev_lin;
};

Tracker* mt_new(double fx_px) {
    // At 160x120 OpenCV's worker threads cost more in hand-offs than they
    // save (~30% of a core measured); this process's images are all small.
    cv::setNumThreads(1);
    auto* t = new Tracker;
    t->fx_px = fx_px;
    return t;
}
void mt_free(Tracker* t) { delete t; }

// Drop tracked points after a frame gap but keep the heading (HeadingTracker.restart).
void mt_restart(Tracker* t) {
    t->base = t->heading;
    t->prev.release(); t->prev_pyr.clear();
    t->key_pts.clear(); t->pts.clear();
    t->has_inverse = false;
}

static void keyframe(Tracker* t, const cv::Mat& gray) {
    t->key_pts = corners_in_rows(gray, 0, static_cast<int>(gray.rows * 0.62), 120, 7);
    t->pts = t->key_pts;
    t->base = t->heading;
}

// Yaw since the keyframe: Theil-Sen slope (all pairs) of bearing change on bearing, then
// a median intercept (HeadingTracker._yaw_since_key).
static void yaw_since_key(Tracker* t, int width, double& yaw, int& inliers) {
    double cx = (width - 1) / 2.0;
    size_t n = t->pts.size();
    std::vector<double> before(n), change(n);
    for (size_t i = 0; i < n; ++i) {
        before[i] = (t->key_pts[i].x - cx) / t->fx_px;
        change[i] = (t->pts[i].x - cx) / t->fx_px - before[i];
    }
    std::vector<double> slopes;
    for (size_t i = 0; i < n; ++i)
        for (size_t j = i + 1; j < n; ++j) {
            double d = before[i] - before[j];
            if (std::abs(d) > 0.05) slopes.push_back((change[i] - change[j]) / d);
        }
    double slope = slopes.empty() ? 0.0 : median(slopes);
    std::vector<double> residual(n);
    for (size_t i = 0; i < n; ++i) residual[i] = change[i] - slope * before[i];
    double intercept = median(residual);
    inliers = 0;
    for (double r : residual) inliers += std::abs(r - intercept) < 0.02;
    yaw = -intercept;  // points drift right in the image when the robot turns left
}

// Outward flow per left / centre / right sector, as 1/TTC (LoomingEstimator._sector_inverse).
static bool sector_inverse(const cv::Mat& before, const std::vector<cv::Mat>& a, const std::vector<cv::Mat>& b,
                           double dt, double out[3]) {
    int h = before.rows, w = before.cols;
    auto p0 = corners_in_rows(before, static_cast<int>(h * 0.1), static_cast<int>(h * 0.65), 150, 5);
    std::vector<cv::Point2f> p1;
    std::vector<uchar> ok;
    track(a, b, p0, p1, ok, kOdoCriteria);
    std::vector<double> ox, oy, fx, fy;
    for (size_t i = 0; i < p0.size(); ++i) {
        if (!ok[i]) continue;
        ox.push_back(p0[i].x - (w - 1) / 2.0); oy.push_back(p0[i].y - (h - 1) / 2.0);
        fx.push_back(p1[i].x - p0[i].x); fy.push_back(p1[i].y - p0[i].y);
    }
    if (ox.size() < 12) return false;
    // Flow = shift (turn or bob) + expansion * offset; drop the shift per axis.
    double c0, c1;
    robust_fit(ox, fx, c0, c1); for (auto& v : fx) v -= c0;
    robust_fit(oy, fy, c0, c1); for (auto& v : fy) v -= c0;
    const double sectors[3][2] = {{0.0, 0.35}, {0.35, 0.65}, {0.65, 1.0}};
    std::vector<double> values[3];
    for (size_t i = 0; i < ox.size(); ++i) {
        double spread = ox[i] * ox[i] + oy[i] * oy[i];
        if (spread <= 100) continue;  // points near centre carry no expansion signal
        double inv = (fx[i] * ox[i] + fy[i] * oy[i]) / spread / dt;
        double x = (ox[i] + (w - 1) / 2.0) / w;
        for (int s = 0; s < 3; ++s)
            if (x >= sectors[s][0] && x < sectors[s][1]) values[s].push_back(inv);
    }
    // 70th percentile: an obstacle needs only part of a sector.
    for (int s = 0; s < 3; ++s) out[s] = values[s].size() >= 4 ? quantile(values[s], 0.7) : 0.0;
    return true;
}

static cv::Mat band(const cv::Mat& gray, double lo, double hi) {
    cv::Mat f;
    gray.rowRange(static_cast<int>(gray.rows * lo), static_cast<int>(gray.rows * hi)).convertTo(f, CV_32F);
    return f;
}

// One 8-bit grayscale frame (any size; the robot uses 160x120) at time t.
void mt_update(Tracker* t, const unsigned char* data, int w, int h, int stride, double ts, Odometry* out) {
    cv::Mat gray = cv::Mat(h, w, CV_8UC1, const_cast<unsigned char*>(data), stride).clone();
    std::vector<cv::Mat> pyr = pyramid(gray);
    cv::Mat ang = band(gray, 0.25, 0.75), lin = band(gray, 0.55, 0.95);
    *out = Odometry{};
    if (t->prev.empty()) {
        keyframe(t, gray);
        t->prev = gray; t->prev_pyr = pyr; t->prev_t = ts; t->prev_ang = ang; t->prev_lin = lin;
        out->heading = t->heading;
        for (double& v : out->ttc) v = 10.0;
        return;
    }
    double dt = std::max(1e-6, ts - t->prev_t);
    out->ready = 1;
    out->dt = dt;

    // Heading: keyframe points followed frame to frame on the shared pyramids.
    double before = t->heading;
    int inliers = 0;
    if (!t->pts.empty()) {
        std::vector<cv::Point2f> nxt;
        std::vector<uchar> ok;
        track(t->prev_pyr, pyr, t->pts, nxt, ok, kOdoCriteria);
        std::vector<cv::Point2f> keep_pts, keep_key;
        for (size_t i = 0; i < nxt.size(); ++i)
            if (ok[i]) { keep_pts.push_back(nxt[i]); keep_key.push_back(t->key_pts[i]); }
        t->pts.swap(keep_pts); t->key_pts.swap(keep_key);
    }
    if (t->pts.size() >= 10) {
        double yaw;
        yaw_since_key(t, w, yaw, inliers);
        if (inliers >= 10) t->heading = t->base + yaw;
    }
    out->heading_fresh = inliers >= 10;
    out->heading_points = inliers;
    if (t->pts.size() < 25 || inliers < 25) keyframe(t, gray);
    out->heading = t->heading;
    out->heading_rate = (t->heading - before) / dt;

    // Looming, smoothed.
    double inv[3];
    if (dt <= 0.2 && sector_inverse(t->prev, t->prev_pyr, pyr, dt, inv)) {
        for (int s = 0; s < 3; ++s)
            t->inverse[s] = t->has_inverse ? t->inverse[s] + 0.4 * (inv[s] - t->inverse[s]) : inv[s];
        t->has_inverse = true;
        out->ttc_fresh = 1;
    }
    for (int s = 0; s < 3; ++s) {
        double v = t->inverse[s];
        out->ttc[s] = t->has_inverse && v > 0.1 ? std::round(std::min(10.0, 1.0 / v) * 100) / 100 : 10.0;
    }

    // Global shifts: horizontal (turning) and vertical in the floor band.
    cv::Point2d shift = cv::phaseCorrelate(t->prev_ang, ang, cv::noArray(), &out->angular_score);
    out->dx = shift.x;
    shift = cv::phaseCorrelate(t->prev_lin, lin, cv::noArray(), &out->linear_score);
    out->dy = shift.y;

    t->prev = gray; t->prev_pyr = pyr; t->prev_t = ts; t->prev_ang = ang; t->prev_lin = lin;
}

// Spread rate (1/s) of each floor row band; NaN where a band has too few
// points (danger.band_rates). Corners are searched band by band so one bright
// tile edge cannot leave a dark rug with none.
void mt_band_rates(const unsigned char* a_data, const unsigned char* b_data, int w, int h, int stride, double dt,
                   double out[3]) {
    cv::Mat a(h, w, CV_8UC1, const_cast<unsigned char*>(a_data), stride);
    cv::Mat b(h, w, CV_8UC1, const_cast<unsigned char*>(b_data), stride);
    const double bands[3][2] = {{0.65, 0.75}, {0.75, 0.85}, {0.85, 1.0}};
    std::vector<cv::Point2f> p0;
    for (auto& bd : bands) {
        auto c = corners_in_rows(a, static_cast<int>(h * bd[0]), static_cast<int>(h * bd[1]), 70, 4);
        p0.insert(p0.end(), c.begin(), c.end());
    }
    std::vector<cv::Point2f> p1;
    std::vector<uchar> ok;
    track(pyramid(a), pyramid(b), p0, p1, ok, kSafetyCriteria);
    for (int k = 0; k < 3; ++k) {
        std::vector<double> off, flow;
        for (size_t i = 0; i < p0.size(); ++i)
            if (ok[i] && p0[i].y >= bands[k][0] * h && p0[i].y < bands[k][1] * h) {
                off.push_back(p0[i].x - (w - 1) / 2.0);
                flow.push_back(p1[i].x - p0[i].x);
            }
        if (off.size() < 6) { out[k] = NAN; continue; }
        // Horizontal flow = turn shift + rate * offset from centre.
        double c0, c1;
        robust_fit(off, flow, c0, c1);
        out[k] = c1 / dt;
    }
}

}  // extern "C"
