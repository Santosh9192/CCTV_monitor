import cv2

# Start webcam
cap = cv2.VideoCapture(0)

if not cap.isOpened():
    print("Error: Camera not found!")
    exit()

print("Camera started successfully!")
print("Press Q to close the camera.")

while True:
    ret, frame = cap.read()

    if not ret:
        print("Unable to capture frame")
        break

    cv2.imshow("Smart CCTV - Live Camera", frame)

    if cv2.waitKey(1) & 0xFF == ord('q'):
        break

# Close camera
cap.release()
cv2.destroyAllWindows()

print("Camera stopped successfully!")