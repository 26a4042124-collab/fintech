/**
 * Camera Preview Module - Hỗ trợ mở camera realtime qua getUserMedia API
 * Tích hợp đồng nhất với OCR Scanner trong add_transaction.html
 */

let cameraStream = null;
let videoElement = null;
let canvasElement = null;

/**
 * Mở camera với getUserMedia API
 */
async function openCameraPreview() {
    try {
        const modalHTML = `
            <div id="camera-modal" class="camera-modal">
                <div class="camera-modal-content">
                    <div class="camera-header">
                        <h3><i class="fa-solid fa-camera"></i> Camera Preview</h3>
                        <button type="button" onclick="closeCameraPreview()" class="btn-close-camera">
                            <i class="fa-solid fa-xmark"></i>
                        </button>
                    </div>
                    <div class="camera-body">
                        <video id="camera-video" autoplay playsinline></video>
                        <canvas id="camera-canvas" style="display:none;"></canvas>
                    </div>
                    <div class="camera-footer">
                        <button type="button" onclick="closeCameraPreview()" class="btn-camera-action secondary">
                            <i class="fa-solid fa-xmark"></i> Hủy
                        </button>
                        <button type="button" onclick="captureFromCamera()" class="btn-camera-action primary">
                            <i class="fa-solid fa-camera"></i> Chụp ảnh
                        </button>
                        <button type="button" onclick="toggleCameraFlash()" class="btn-camera-action secondary">
                            <i class="fa-solid fa-lightbulb"></i> Đèn flash
                        </button>
                    </div>
                </div>
            </div>
        `;

        const tempDiv = document.createElement('div');
        tempDiv.innerHTML = modalHTML;
        document.body.appendChild(tempDiv.firstElementChild);

        videoElement = document.getElementById('camera-video');
        canvasElement = document.getElementById('camera-canvas');

        const constraints = {
            video: {
                facingMode: 'environment',
                width: { ideal: 1920 },
                height: { ideal: 1080 }
            },
            audio: false
        };

        cameraStream = await navigator.mediaDevices.getUserMedia(constraints);
        videoElement.srcObject = cameraStream;
    } catch (error) {
        console.error('Camera error:', error);

        let errorMsg = 'Không thể mở camera. ';
        if (error.name === 'NotAllowedError') {
            errorMsg += 'Vui lòng cấp quyền truy cập camera.';
        } else if (error.name === 'NotFoundError') {
            errorMsg += 'Không tìm thấy camera trên thiết bị.';
        } else if (error.name === 'NotReadableError') {
            errorMsg += 'Camera đang được sử dụng bởi ứng dụng khác.';
        } else {
            errorMsg += error.message;
        }

        alert(errorMsg);
        closeCameraPreview();
    }
}

/**
 * Đóng camera và cleanup
 */
function closeCameraPreview() {
    if (cameraStream) {
        cameraStream.getTracks().forEach(track => track.stop());
        cameraStream = null;
    }

    const modal = document.getElementById('camera-modal');
    if (modal) {
        modal.remove();
    }

    videoElement = null;
    canvasElement = null;
}

/**
 * Chụp ảnh từ camera preview và gửi Base64 qua /api/ocr/camera-capture
 */
async function captureFromCamera() {
    if (!videoElement || !canvasElement || !videoElement.videoWidth) {
        alert('Camera chưa sẵn sàng, vui lòng chờ 1 giây rồi thử lại.');
        return;
    }

    try {
        canvasElement.width = videoElement.videoWidth;
        canvasElement.height = videoElement.videoHeight;

        const ctx = canvasElement.getContext('2d');
        ctx.drawImage(videoElement, 0, 0);

        const base64data = canvasElement.toDataURL('image/jpeg', 0.9);
        closeCameraPreview();

        await sendCameraBase64ToOcr(base64data);
    } catch (error) {
        console.error('Capture error:', error);
        alert('Lỗi khi chụp ảnh: ' + error.message);
    }
}

/**
 * Gửi ảnh chụp Base64 đến /api/ocr/camera-capture và dùng chung pipeline hiển thị với add_transaction.html
 */
async function sendCameraBase64ToOcr(base64data) {
    const ocrBody = document.getElementById('ocr-body');
    if (ocrBody && ocrBody.style.display === 'none' && typeof toggleOcrSection === 'function') {
        toggleOcrSection();
    }

    document.getElementById('ocr-upload-area').style.display = 'none';
    document.getElementById('ocr-loading').style.display = 'block';
    document.getElementById('ocr-result-area').style.display = 'none';

    try {
        const response = await fetch('/api/ocr/camera-capture', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ image: base64data })
        });

        const contentType = (response.headers.get('content-type') || '').toLowerCase();
        if (!contentType.includes('application/json')) {
            throw new Error(`Lỗi máy chủ (HTTP ${response.status}). Vui lòng thử lại!`);
        }
        const result = await response.json();

        if (typeof window.handleOcrApiResponse === 'function') {
            window.handleOcrApiResponse(result, base64data);
        } else {
            document.getElementById('ocr-loading').style.display = 'none';
            alert(result.ok ? 'Quét hóa đơn thành công!' : ('Lỗi OCR: ' + (result.error || 'Không xác định')));
        }
    } catch (error) {
        document.getElementById('ocr-loading').style.display = 'none';
        console.error('Camera OCR error:', error);
        alert(error.message || 'Không thể quét hóa đơn từ camera. Vui lòng thử lại.');
        if (typeof resetOcrScanner === 'function') {
            resetOcrScanner();
        }
    }
}

/**
 * Toggle camera flash (nếu thiết bị hỗ trợ)
 */
async function toggleCameraFlash() {
    if (!cameraStream) return;

    try {
        const track = cameraStream.getVideoTracks()[0];
        const capabilities = track.getCapabilities ? track.getCapabilities() : {};

        if (capabilities.torch) {
            const currentSettings = track.getSettings();
            const newTorchState = !currentSettings.torch;

            await track.applyConstraints({
                advanced: [{ torch: newTorchState }]
            });
        } else {
            alert('Thiết bị không hỗ trợ đèn flash camera');
        }
    } catch (error) {
        console.error('Flash toggle error:', error);
    }
}

/**
 * Wrapper tương thích nếu gọi upload trực tiếp bằng Blob/File
 */
async function processOcrImage(file, previewUrl) {
    const ocrBody = document.getElementById('ocr-body');
    if (ocrBody && ocrBody.style.display === 'none' && typeof toggleOcrSection === 'function') {
        toggleOcrSection();
    }

    document.getElementById('ocr-upload-area').style.display = 'none';
    document.getElementById('ocr-loading').style.display = 'block';
    document.getElementById('ocr-result-area').style.display = 'none';

    const formData = new FormData();
    formData.append('receipt', file, (file && file.name) || 'camera_capture.jpg');

    try {
        const response = await fetch('/api/ocr/scan-receipt', {
            method: 'POST',
            body: formData
        });

        const contentType = (response.headers.get('content-type') || '').toLowerCase();
        if (!contentType.includes('application/json')) {
            throw new Error(`Lỗi máy chủ (HTTP ${response.status}). Vui lòng thử lại!`);
        }
        const result = await response.json();

        if (typeof window.handleOcrApiResponse === 'function') {
            window.handleOcrApiResponse(result, previewUrl);
        }
    } catch (error) {
        document.getElementById('ocr-loading').style.display = 'none';
        console.error('OCR error:', error);
        alert(error.message || 'Không thể quét hóa đơn. Vui lòng thử lại.');
        if (typeof resetOcrScanner === 'function') {
            resetOcrScanner();
        }
    }
}

// Export các hàm camera ra global scope (KHÔNG ghi đè updateOcrTotal của add_transaction.html)
window.openCameraPreview = openCameraPreview;
window.closeCameraPreview = closeCameraPreview;
window.captureFromCamera = captureFromCamera;
window.toggleCameraFlash = toggleCameraFlash;
window.sendCameraBase64ToOcr = sendCameraBase64ToOcr;
window.processOcrImage = processOcrImage;
