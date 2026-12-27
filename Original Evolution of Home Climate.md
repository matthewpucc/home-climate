# Phase 2

## Inital prompt

Lets draft a plan. 

I want to shift the way we are thinking about the home climate system. I want the individual serin devices plugged into the heat pump heads to run the show. We have already seen that the thread mesh network we build for the serins have been stable. i want move the bulk of our runtime logic into these esp32c6's (i will be referring to this as firmware). 

## Background

The heat pump system I use at home is not designed for rapid cycling. Nor can it handle single room runs at full speed with a significant offset on the set temperature. We need room by room temperature smoothing across the 4 heads to reduce wear on the heat pump and various other issues like coolant restrictions causing whining at the heads. This also should be balanced with competing needs.

The heads will talk to each over using threads. I want to build them using esphome in home assistant. home assistant will join their dedicated threads network. They will exchange data from the threads network. HA should log the status announcements from each head. HA should be able to set the desired temp, emergency boundaries, and a mode selector that only includes auto and off. The heads will negotiate the active heating or cooling. Ideally this would happen with voting with each node presenting its evidence to the group. A rules engine will assign weights to the evidence and the winner is allows 20 minutes of control of the active mode.   

## Controls

## Inputs

### Temperature and Humidity 
I want to consume some sort of allow listed threads announcements/discovery/broadcasts for temp and humidity on the serin. It will only listen for sensors configured and explicitly allowed in the firmware at runtime. These probes will be averaged and known as the current state of the room and fed as the live temp to the head. While we source threads sensors (make a note to clean that up in taskhold), home assistant instance will publish the existing rooms' pre computed aggregate temp using our mechanism. Adding sensors directly will be one of the last steps in this project. If we stop receiving a full minute of input from the remote probes, fall back to the internal head's temp. When we see 61 seconds and at least two reports on the head, we can resume external input  collection.

## Outputs

### Current Status

This will broadcast the current state of the head. This includes the temperature as the device see's it in that moment (including an idicator if that is missing). It will broadcast the active desired temperature, active desired mode, and active state of the mode the head is in. This announcement will be done under the node name. So it can be consumed by voting members and guests.

## Lets go

Outline a strategy for building this out. Start with a feasibility study and design a development dag. Each step strive to fan out over subagents. If any of the active steps subagents are not done and they are needed next, dont proceed without completetion. Subagents should considered questionable with no observed activity in the previous 5 minute with being marked stale at 1 hour (configuratable). Fail and update taskhold as input required from me. Draft a self contained html presentation of the plan and sequence of events. If anything needs clarification, get it upfront as much as is possible.

_Confirm these instructions with me and wait for input on how to proceed._
