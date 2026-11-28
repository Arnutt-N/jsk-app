'use client'

import { useCallback, useRef, useState } from 'react'

import type { District, Province, SubDistrict } from '../types/location'
import { fetchDistricts, fetchSubDistricts } from '@/lib/liff/location-cascade'
import { logger } from '@/lib/logger'

export interface LocationSelection {
  province: string
  district: string
  sub_district: string
}

/**
 * Province → district → sub-district cascade shared by the service-request
 * family (service-request, request-v2, service-request-single). Owns the
 * option lists, the selected ids, the spinners, the latest-lookup error
 * state, and the stale-response guards; the page owns the form names through
 * `onSelectionChange`.
 */
export function useLocationCascade(
  onSelectionChange: (patch: Partial<LocationSelection>) => void,
) {
  const [districts, setDistricts] = useState<District[]>([])
  const [subDistricts, setSubDistricts] = useState<SubDistrict[]>([])
  const [loadingDistricts, setLoadingDistricts] = useState(false)
  const [loadingSubDistricts, setLoadingSubDistricts] = useState(false)
  const [districtError, setDistrictError] = useState<string | null>(null)
  const [subDistrictError, setSubDistrictError] = useState<string | null>(null)
  const [selectedProvinceId, setSelectedProvinceId] = useState<number | null>(null)
  const [selectedDistrictId, setSelectedDistrictId] = useState<number | null>(null)
  const provinceReqRef = useRef(0)
  const districtReqRef = useRef(0)

  // Every lookup owns a token. A response only writes state when it still
  // owns the latest token, so the newest request wins over any older one.
  const loadDistricts = useCallback(async (provinceId: number) => {
    const req = ++provinceReqRef.current
    setLoadingDistricts(true)
    setDistrictError(null)
    try {
      const data = await fetchDistricts(provinceId)
      if (provinceReqRef.current !== req) return
      setDistricts(data)
    } catch (err) {
      if (provinceReqRef.current !== req) return
      logger.error(err)
      setDistrictError(err instanceof Error ? err.message : 'ไม่สามารถโหลดรายชื่ออำเภอได้')
    } finally {
      if (provinceReqRef.current === req) setLoadingDistricts(false)
    }
  }, [])

  const loadSubDistricts = useCallback(async (districtId: number) => {
    const req = ++districtReqRef.current
    setLoadingSubDistricts(true)
    setSubDistrictError(null)
    try {
      const data = await fetchSubDistricts(districtId)
      if (districtReqRef.current !== req) return
      setSubDistricts(data)
    } catch (err) {
      if (districtReqRef.current !== req) return
      logger.error(err)
      setSubDistrictError(err instanceof Error ? err.message : 'ไม่สามารถโหลดรายชื่อตำบลได้')
    } finally {
      if (districtReqRef.current === req) setLoadingSubDistricts(false)
    }
  }, [])

  const selectProvince = useCallback(
    async (rawValue: string, provinces: Province[]) => {
      const provinceId = parseInt(rawValue)
      const provinceObj = provinces.find((p) => p.PROVINCE_ID === provinceId)
      setSelectedProvinceId(provinceId)
      // Invalidate in-flight lookups before the synchronous list reset.
      provinceReqRef.current += 1
      districtReqRef.current += 1
      setDistricts([])
      setSubDistricts([])
      setSelectedDistrictId(null)
      setDistrictError(null)
      setSubDistrictError(null)
      setLoadingSubDistricts(false)
      onSelectionChange({
        province: provinceObj?.PROVINCE_THAI ?? '',
        district: '',
        sub_district: '',
      })
      if (!provinceId) {
        setLoadingDistricts(false)
        return
      }
      await loadDistricts(provinceId)
    },
    [loadDistricts, onSelectionChange],
  )

  const selectDistrict = useCallback(
    async (rawValue: string, districtList: District[]) => {
      const districtId = parseInt(rawValue)
      const districtObj = districtList.find((d) => d.DISTRICT_ID === districtId)
      setSelectedDistrictId(districtId)
      districtReqRef.current += 1
      setSubDistricts([])
      setSubDistrictError(null)
      onSelectionChange({
        district: districtObj?.DISTRICT_THAI ?? '',
        sub_district: '',
      })
      if (!districtId) {
        setLoadingSubDistricts(false)
        return
      }
      await loadSubDistricts(districtId)
    },
    [loadSubDistricts, onSelectionChange],
  )

  const selectSubDistrict = useCallback(
    (rawValue: string, subDistrictList: SubDistrict[]) => {
      const subDistrictId = parseInt(rawValue)
      const subObj = subDistrictList.find((s) => s.SUB_DISTRICT_ID === subDistrictId)
      onSelectionChange({ sub_district: subObj?.SUB_DISTRICT_THAI ?? '' })
    },
    [onSelectionChange],
  )

  // Retry the latest failed lookup without touching the other form fields.
  const retryDistricts = useCallback(() => {
    if (selectedProvinceId) void loadDistricts(selectedProvinceId)
  }, [loadDistricts, selectedProvinceId])

  const retrySubDistricts = useCallback(() => {
    if (selectedDistrictId) void loadSubDistricts(selectedDistrictId)
  }, [loadSubDistricts, selectedDistrictId])

  const reset = useCallback(() => {
    setDistricts([])
    setSubDistricts([])
    setSelectedProvinceId(null)
    setSelectedDistrictId(null)
    setLoadingDistricts(false)
    setLoadingSubDistricts(false)
    setDistrictError(null)
    setSubDistrictError(null)
    provinceReqRef.current += 1
    districtReqRef.current += 1
  }, [])

  return {
    districts,
    subDistricts,
    loadingDistricts,
    loadingSubDistricts,
    districtError,
    subDistrictError,
    selectedProvinceId,
    selectedDistrictId,
    selectProvince,
    selectDistrict,
    selectSubDistrict,
    retryDistricts,
    retrySubDistricts,
    reset,
  }
}

export type LocationCascade = ReturnType<typeof useLocationCascade>
