The setup app uses `best.pt` to find dials in the received JPEG from either camera. Once the operator selects a dial, the camera sends more detail and the host uses the original prediction and visible needle to read it. Operators can save named scales that increase or decrease. `compress_gauge` remains available for offline crop and compression experiments. See the [setup guide](../setup-app/README.md#aim-and-select-a-gauge) and the [offline camera and crop examples](../training/compression/README.md).

There are three files inside the Machine Learning Gauge Reader file
1. Gauge Reader.py
2. Compress_gauge.py
3. best.pt

(1) is the main file that will read the GaugeReader by getting the photos, collecting the maximum/minumum values,
 then find the angle of the pin. The code can become adjusted for the website used from the Main device (Jetson Nano)
Adjust the file explore'rs 
 
 (2) This is a script used to compress gauges from photos in order to provide data (for training) at under 5kB!

 
 (3) The best.pt is going to be the training resutls from the Machine Learning, it is dependent on determining the values of the 
 gauges. Put the two files together in order for them to work!
